"""Allowed IPs: who may reach the lab's firewall-restricted ports, besides the Studio itself."""

import dataclasses

import pytest
from fastapi.testclient import TestClient

from ep_studio.engine import ALLOWED_IPS_FILE, Engine, StudioError
from ep_studio.lab import MAX_ALLOWED_IPS, LabError, LabSpec, build_tfvars, parse_allowed_ips, read_allowed_ips
from ep_studio.web import create_app

PORTAL = 'export AWS_ACCESS_KEY_ID="ASIAX"\nexport AWS_SECRET_ACCESS_KEY="sec"\nexport AWS_SESSION_TOKEN="tok"\n'
FORM = {"prefix": "lab1", "region": "eu-central-1", "harvester_node_count": "1"}


def test_parse_allowed_ips():
    assert parse_allowed_ips("") == ()
    assert parse_allowed_ips(" 203.0.113.10, 198.51.100.9/24\n192.0.2.1 203.0.113.10/32") == (
        "203.0.113.10/32", "198.51.100.0/24", "192.0.2.1/32")
    assert parse_allowed_ips(["203.0.113.10", "203.0.113.10"]) == ("203.0.113.10/32",)
    for bad in ("not-an-ip", "300.1.1.1", "2001:db8::1", "1.2.3.4/33"):
        with pytest.raises(LabError, match="allowed_ips"):
            parse_allowed_ips(bad)
    with pytest.raises(LabError, match=f"at most {MAX_ALLOWED_IPS}"):
        parse_allowed_ips(",".join(f"192.0.2.{i}" for i in range(MAX_ALLOWED_IPS + 1)))


def test_tfvars_has_the_list_only_when_given():
    without = build_tfvars(LabSpec("lab1", "eu-central-1", False, 1), "Pw1aaaaaaaaaaaaaaaaa", "Tk1aaaaaaaaaaaaaaaaa")
    assert "public_ip_source_addresses" not in without  # harvester-cloud's default: its own IP
    spec = LabSpec("lab1", "eu-central-1", False, 1, allowed_ips=("203.0.113.10/32", "198.51.100.0/24"))
    text = build_tfvars(spec, "Pw1aaaaaaaaaaaaaaaaa", "Tk1aaaaaaaaaaaaaaaaa")
    assert 'public_ip_source_addresses = ["203.0.113.10/32", "198.51.100.0/24"]\n' in text
    assert read_allowed_ips(text) == spec.allowed_ips
    with pytest.raises(LabError):
        LabSpec("lab1", "eu-central-1", False, 1, allowed_ips=("nope",)).validate()


def _project_file(engine, dep_id, name):
    with engine._read_archive(engine.get(dep_id)) as tar:
        member = next((m for m in tar.getmembers() if m.name.endswith(f"projects/aws/{name}")), None)
        return tar.extractfile(member).read().decode() if member else None


def test_apply_adds_the_studio_ip(engine):
    spec = LabSpec("lab1", "eu-central-1", False, 1, allowed_ips=("203.0.113.10/32",))
    dep_id = engine.create_lab(spec)
    assert engine.allowed_ips(dep_id) == ("203.0.113.10/32",)
    assert engine.apply(dep_id) == "active"
    # The Studio's own IP first, then the user's: harvester-cloud's own detection is replaced by the list.
    assert _project_file(engine, dep_id, ALLOWED_IPS_FILE) == (
        'public_ip_source_addresses = ["198.51.100.7/32", "203.0.113.10/32"]\n')
    assert "Lab firewall open to: 198.51.100.7/32, 203.0.113.10/32" in engine.log(dep_id)
    assert engine.destroy(dep_id) == "destroyed"
    assert engine.allowed_ips(dep_id) == ()


def test_without_allowed_ips_nothing_changes(engine):
    dep_id = engine.create_lab(LabSpec("lab1", "eu-central-1", False, 1))
    assert engine.apply(dep_id) == "active"
    assert _project_file(engine, dep_id, ALLOWED_IPS_FILE) is None
    assert engine.allowed_ips(dep_id) == ()


def test_studio_ip_already_in_the_list_is_not_repeated(engine):
    dep_id = engine.create_lab(LabSpec("lab1", "eu-central-1", False, 1, allowed_ips=("198.51.100.7/32",)))
    engine.apply(dep_id)
    assert _project_file(engine, dep_id, ALLOWED_IPS_FILE) == 'public_ip_source_addresses = ["198.51.100.7/32"]\n'


def test_cli_tfvars_with_a_bad_list_is_rejected(engine, tfvars):
    with pytest.raises(StudioError, match="allowed_ips"):
        engine.create_deployment(tfvars() + 'public_ip_source_addresses = ["1.2.3"]\n')


def test_egress_ip_lookup(settings, tmp_path):
    answer = tmp_path / "ip.txt"
    answer.write_text("192.0.2.44\n")
    looked_up = dataclasses.replace(settings, egress_ip=None, egress_ip_url=answer.as_uri())
    with Engine(looked_up) as e:
        assert e.egress_ip() == "192.0.2.44"
    answer.write_text("<html>error</html>")
    with Engine(looked_up) as e, pytest.raises(StudioError, match="EP_STUDIO_EGRESS_IP"):
        e.egress_ip()


def test_failed_lookup_fails_the_apply_before_terraform(settings, tmp_path):
    broken = dataclasses.replace(settings, egress_ip=None, egress_ip_url=(tmp_path / "missing").as_uri())
    with Engine(broken) as e:
        e.set_aws_credentials("AKIAFAKEFAKEFAKE", "fake-secret-value")
        dep_id = e.create_lab(LabSpec("lab1", "eu-central-1", False, 1, allowed_ips=("203.0.113.10",)))
        with pytest.raises(StudioError):
            e.apply(dep_id)
        dep = e.get(dep_id)
        assert dep["status"] == "failed" and "public IP" in dep["last_error"]
        assert "terraform apply" not in e.log(dep_id)


@pytest.fixture
def ui(web_settings, monkeypatch):
    def make(client_ip="testclient"):
        app = create_app(web_settings)
        c = TestClient(app, client=(client_ip, 50000))
        c.jobs = app.state.jobs
        return c
    return make


def test_create_form_field_and_lab_page(ui):
    with ui() as client:
        assert 'name="allowed_ips"' in client.get("/create").text
        assert "data-add-ip" not in client.get("/create").text  # not a public address: no button
        client.post("/credentials", data={"text": PORTAL})
        r = client.post("/create", data={**FORM, "allowed_ips": "bad ip"})
        assert "is not an IPv4 address" in r.text and 'value="bad ip"' in r.text
        r = client.post("/create", data={**FORM, "allowed_ips": "203.0.113.10, 198.51.100.0/24"})
        dep_id = r.text.split("/instances/")[1].split('"')[0]
        client.jobs.wait_all()
        page = client.get(f"/instances/{dep_id}").text
        assert "<code>203.0.113.10/32</code> <code>198.51.100.0/24</code>" in page


def test_add_my_ip_button_for_a_public_client(ui):
    with ui("9.9.9.9") as client:  # a public address (documentation ranges are not "global")
        assert 'data-add-ip="9.9.9.9"' in client.get("/create").text
    with ui("10.1.2.3") as client:  # private network: meaningless to AWS
        assert "data-add-ip" not in client.get("/create").text


def test_api_accepts_allowed_ips(ui):
    with ui() as client:
        client.put("/api/credentials", json={"text": PORTAL})
        lab = {"prefix": "lab1", "region": "eu-central-1"}
        r = client.post("/api/deployments", json={**lab, "allowed_ips": ["2001:db8::1"]})
        assert r.status_code == 400 and "IPv6" in r.json()["detail"]
        r = client.post("/api/deployments", json={**lab, "allowed_ips": ["203.0.113.10"]})
        assert r.status_code == 202
        client.jobs.wait_all()
        assert client.get("/api/options").json()["max_allowed_ips"] == MAX_ALLOWED_IPS
