import dataclasses
import pytest
from starlette.testclient import TestClient

from ep_studio.cli import main
from ep_studio.credentials import parse_do_token
from ep_studio.engine import Engine, StudioError
from ep_studio.lab import DO_REGIONS, LabError, LabSpec, build_tfvars
from ep_studio.web import create_app


def test_parse_do_token():
    # Raw token
    token = "dop_v1_dummy_unit_test_token_1234567890"
    assert parse_do_token(token) == token
    assert parse_do_token(f'"{token}"') == token

    # Env export formats
    assert parse_do_token(f'export DO_TOKEN="{token}"') == token
    assert parse_do_token(f"export DIGITALOCEAN_TOKEN={token}") == token
    assert parse_do_token(f'DIGITALOCEAN_ACCESS_TOKEN="{token}"') == token
    assert parse_do_token(f'do_token = "{token}"') == token

    # Invalid / empty
    assert parse_do_token("") is None
    assert parse_do_token("   ") is None
    assert parse_do_token("hello world") is None
    assert parse_do_token("export AWS_ACCESS_KEY_ID=123") is None


def test_do_labspec_and_build_tfvars():
    spec = LabSpec("dolab", "fra1", False, 1, provider="digitalocean")
    spec.validate()

    # Invalid DO region
    with pytest.raises(LabError, match="region: must be one of"):
        LabSpec("dolab", "eu-central-1", False, 1, provider="digitalocean").validate()

    # Valid DO regions
    for r in ("fra1", "ams3", "nyc1", "lon1"):
        LabSpec("dolab", r, False, 1, provider="digitalocean").validate()

    # build_tfvars includes do_token and excludes spot_instance
    tfvars = build_tfvars(spec, "HarvPass.123", "HarvToken.123", do_token="my-token-123")
    assert 'prefix                     = "dolab"' in tfvars
    assert 'region                     = "fra1"' in tfvars
    assert 'do_token                   = "my-token-123"' in tfvars
    assert 'harvester_password         = "HarvPass.123"' in tfvars
    assert 'harvester_first_node_token = "HarvToken.123"' in tfvars
    assert "spot_instance" not in tfvars


def test_do_credentials_and_engine_lifecycle(settings, fake_doctl, tfvars_do):
    e = Engine(fake_doctl)
    assert e.do_credentials_info() is None
    assert e.check_do_credentials()[0] == "missing"

    e.set_do_credentials("dop_v1_test_token_123456789")
    info = e.do_credentials_info()
    assert info is not None
    state, message = e.check_do_credentials()
    assert state == "valid"
    assert "user@example.com" in message

    # Create lab via spec
    spec = LabSpec("do-lab1", "fra1", False, 1, provider="digitalocean")
    dep_id = e.create_lab(spec, name="My DO Lab")
    dep = e.get(dep_id)
    assert dep["provider"] == "digitalocean"
    assert dep["prefix"] == "do-lab1"
    assert dep["region"] == "fra1"

    # Verify that secrets are recorded and do_token is inside stored tfvars
    secrets = e.lab_secrets(dep_id)
    assert "harvester_password" in secrets
    raw_tfvars = e._tfvars(dep).decode()
    assert 'do_token                   = "dop_v1_test_token_123456789"' in raw_tfvars
    assert "spot_instance" not in raw_tfvars

    # Apply: runs fake terraform with do_token in tfvars and NO AWS env vars
    status = e.apply(dep_id)
    assert status == "active"
    kc = e.kubeconfig(dep_id)
    assert b"clusters: [do-lab1]" in kc

    # Destroy
    status = e.destroy(dep_id)
    assert status == "destroyed"
    e.close()


def test_do_rejected_credentials_prevent_deploy(fake_doctl, monkeypatch, tfvars_do):
    e = Engine(fake_doctl)
    e.set_do_credentials("dop_v1_bad_token")

    monkeypatch.setenv("FAKE_DO_REJECT", "1")
    state, msg = e.check_do_credentials()
    assert state == "rejected"

    spec = LabSpec("do-lab2", "fra1", False, 1, provider="digitalocean")
    with pytest.raises(StudioError, match="DigitalOcean token rejected"):
        e.create_lab(spec)
    e.close()


def test_cli_do_credentials_and_deploy(settings, tmp_path, capsys):
    # Set credentials via CLI
    assert main(["creds", "set", "--do-token", "dop_v1_cli_token_123456", "--no-verify"]) == 0
    assert "Saved." in capsys.readouterr().out

    # Status check
    assert main(["creds", "status"]) == 0
    out = capsys.readouterr().out
    assert "DigitalOcean:" in out and "configured" in out

    # Deploy with DO tfvars
    lab = tmp_path / "do.tfvars"
    lab.write_text(
        'prefix = "do-cli"\nregion = "fra1"\nharvester_version = "v1.9.0"\ndo_token = "dop_v1_cli_token_123456"\n'
    )
    assert main(["deploy", "--tfvars", str(lab)]) == 0
    out = capsys.readouterr().out
    assert "running terraform apply..." in out
    assert "Apply complete!" in out


def test_web_api_digitalocean_lifecycle(web_settings):
    client = TestClient(create_app(web_settings), base_url="http://localhost")

    # Options endpoint returns both providers and DO regions
    opts = client.get("/api/options?provider=digitalocean").json()
    assert "digitalocean" in opts["providers"]
    assert "fra1" in opts["regions"]
    assert opts["defaults"]["region"] == "fra1"

    # Credentials API for DigitalOcean
    res = client.get("/api/credentials?provider=digitalocean").json()
    assert res["configured"] is False

    put_res = client.put(
        "/api/credentials",
        json={"provider": "digitalocean", "do_token": "dop_v1_web_token_1234567890"},
    )
    assert put_res.status_code == 200
    assert put_res.json()["configured"] is True

    # Create DigitalOcean deployment
    create_res = client.post(
        "/api/deployments",
        json={
            "provider": "digitalocean",
            "prefix": "do-web1",
            "region": "fra1",
            "harvester_node_count": 1,
            "ttl": "24h",
        },
    )
    assert create_res.status_code == 202
    dep_id = create_res.json()["id"]

    dep = client.get(f"/api/deployments/{dep_id}").json()
    assert dep["provider"] == "digitalocean"
    assert dep["prefix"] == "do-web1"
    assert dep["region"] == "fra1"


def test_ui_digitalocean_forms_and_badge(web_settings, fake_doctl):
    client = TestClient(create_app(web_settings), base_url="http://localhost")

    # Save DO credentials via UI form
    r = client.post(
        "/credentials/digitalocean",
        data={"text": 'export DO_TOKEN="dop_v1_ui_token_1234567890"'},
    )
    assert r.status_code == 200
    assert "Saved." in r.text
    assert "configured" in r.text

    # In demo mode, verification is disabled
    badge = client.get("/credentials/badge?provider=digitalocean&long=1")
    assert badge.status_code == 200
    assert "Not checked with DigitalOcean: credentials check disabled." in badge.text

    # With verification enabled (fake_doctl)
    verified_settings = dataclasses.replace(fake_doctl, demo=True, verify_credentials=True)
    verified_client = TestClient(create_app(verified_settings), base_url="http://localhost")
    verified_client.post(
        "/credentials/digitalocean",
        data={"text": 'export DO_TOKEN="dop_v1_ui_token_1234567890"'},
    )
    vbadge = verified_client.get("/credentials/badge?provider=digitalocean&long=1")
    assert vbadge.status_code == 200
    assert "DigitalOcean accepts the token now" in vbadge.text

    # Create lab via UI form
    r = verified_client.post(
        "/create",
        data={
            "provider": "digitalocean",
            "prefix": "do-ui1",
            "region": "fra1",
            "harvester_node_count": "1",
            "ttl": "24h",
        },
    )
    assert r.status_code == 200
    assert "Creating lab" in r.text or "do-ui1" in r.text


def test_create_page_with_only_digitalocean_credentials(web_settings):
    client = TestClient(create_app(web_settings), base_url="http://localhost")
    # Initially no credentials
    page = client.get("/create").text
    assert "No AWS credentials yet" in page

    # Save only DigitalOcean credentials
    client.post("/credentials/digitalocean", data={"text": "dop_v1_only_do_token"})

    # Now open /create: provider defaults to DigitalOcean, button is enabled, no AWS notice
    page = client.get("/create").text
    assert '<option value="digitalocean" selected>' in page
    assert 'id="aws-creds-notice" class="notice bad" style="display:none;"' in page
    assert 'id="do-creds-notice" class="notice bad" style="display:none;"' in page
    assert 'id="create-submit-btn"' in page
    assert 'id="create-submit-btn" disabled' not in page


def test_real_ui_mode(settings):
    real_settings = dataclasses.replace(settings, real_ui=True, demo=False)
    app = create_app(real_settings)
    client = TestClient(app, base_url="http://localhost")
    res = client.get("/instances")
    assert res.status_code == 200
    assert "DEMO" not in res.text


def test_reap_multi_provider(fake_doctl, monkeypatch, tfvars, tfvars_do):
    e = Engine(fake_doctl)
    e.set_aws_credentials("AKIAFAKEFAKEFAKE", "fake-secret-value")
    e.set_do_credentials("dop_v1_fake_token")

    # Create one AWS and one DO lab
    dep_aws = e.create_deployment(tfvars("aws-reap"), ttl_value="1h", provider="aws")
    dep_do = e.create_deployment(tfvars_do("do-reap"), ttl_value="1h", provider="digitalocean")

    # Apply both to give them an archive_key
    e.apply(dep_aws)
    e.apply(dep_do)

    # Fast forward time
    e.db.update_deployment(dep_aws, expires_at="2020-01-01T00:00:00Z")
    e.db.update_deployment(dep_do, expires_at="2020-01-01T00:00:00Z")

    destroyed = []
    messages = e.reap(lambda dep_id: destroyed.append(dep_id))
    assert dep_aws in destroyed
    assert dep_do in destroyed
    e.close()


def test_custom_lab_variables_validation_and_tfvars():
    # Valid custom spec
    spec = LabSpec(
        prefix="custom-lab",
        region="fra1",
        spot_instance=False,
        harvester_node_count=3,
        provider="digitalocean",
        harvester_cluster_size="medium",
        data_disk_count=2,
        data_disk_size=500,
        harvester_version="v1.9.1",
        harvester_airgapped=True,
        harvester_witness_node=True,
    )
    spec.validate()

    tfvars = build_tfvars(spec, "Pass.123", "Tok.123", do_token="dop_token")
    assert 'harvester_cluster_size     = "medium"' in tfvars
    assert "data_disk_count            = 2" in tfvars
    assert "data_disk_size             = 500" in tfvars
    assert 'harvester_version          = "v1.9.1"' in tfvars
    assert "harvester_airgapped        = true" in tfvars
    assert "harvester_witness_node     = true" in tfvars

    # Witness node must have exactly 3 nodes
    with pytest.raises(LabError, match="harvester_witness_node: when true, harvester_node_count must be 3"):
        LabSpec("custom-lab", "fra1", False, 1, harvester_witness_node=True).validate()
    with pytest.raises(LabError, match="harvester_witness_node: when true, harvester_node_count must be 3"):
        LabSpec("custom-lab", "fra1", False, 5, harvester_witness_node=True).validate()

    # Invalid cluster size
    with pytest.raises(LabError, match="harvester_cluster_size: must be 'small' or 'medium'"):
        LabSpec("custom-lab", "fra1", False, 1, harvester_cluster_size="huge").validate()

    # Invalid data disk count (< 1)
    with pytest.raises(LabError, match="data_disk_count: must be at least 1"):
        LabSpec("custom-lab", "fra1", False, 1, data_disk_count=0).validate()

    # Invalid version (doesn't start with 'v')
    with pytest.raises(LabError, match="harvester_version: must start with 'v'"):
        LabSpec("custom-lab", "fra1", False, 1, harvester_version="1.9.1").validate()


def test_api_and_ui_with_custom_variables(web_settings):
    client = TestClient(create_app(web_settings), base_url="http://localhost")
    client.post("/credentials/digitalocean", data={"text": "dop_v1_fake_token"})

    # Options endpoint has cluster sizes and default version
    opts = client.get("/api/options?provider=digitalocean").json()
    assert "small" in opts["cluster_sizes"]
    assert "medium" in opts["cluster_sizes"]
    assert opts["default_harvester_version"] == "v1.9.1"
    assert opts["defaults"]["data_disk_size"] == 350

    # Create via API with custom variables
    res = client.post(
        "/api/deployments",
        json={
            "provider": "digitalocean",
            "prefix": "do-custom",
            "region": "fra1",
            "harvester_node_count": 3,
            "harvester_cluster_size": "medium",
            "data_disk_count": 2,
            "data_disk_size": 400,
            "harvester_version": "v1.9.1",
            "harvester_witness_node": True,
            "harvester_airgapped": True,
        },
    )
    assert res.status_code == 202
    dep_id = res.json()["id"]

    # Create via UI with custom variables
    ui_res = client.post(
        "/create",
        data={
            "provider": "digitalocean",
            "prefix": "do-ui-cust",
            "region": "fra1",
            "harvester_node_count": "3",
            "harvester_cluster_size": "medium",
            "data_disk_count": "2",
            "data_disk_size": "500",
            "harvester_version": "v1.9.1",
            "harvester_witness_node": "true",
            "harvester_airgapped": "true",
            "ttl": "24h",
        },
    )
    assert ui_res.status_code == 200
    assert "Creating lab" in ui_res.text or "do-ui-cust" in ui_res.text

