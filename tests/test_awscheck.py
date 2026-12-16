"""The check, when a lab is created, that AWS does not already use the names of its prefix (awscheck.py).

AWS is moto, an in-memory AWS: nothing reaches the network.
"""

import dataclasses

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from ep_studio import awscheck, engine as engine_module
from ep_studio.engine import Engine, StudioError

CREDS = {"AWS_ACCESS_KEY_ID": "AKIAFAKEFAKEFAKE", "AWS_SECRET_ACCESS_KEY": "fake-secret-value"}
REGION = "eu-west-1"


@pytest.fixture
def aws(monkeypatch):
    for var in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    with mock_aws():
        yield boto3.Session(region_name=REGION, aws_access_key_id=CREDS["AWS_ACCESS_KEY_ID"],
                            aws_secret_access_key=CREDS["AWS_SECRET_ACCESS_KEY"])


def test_free_prefix(aws):
    assert awscheck.find_name_clashes(CREDS, "lab1", REGION) == []


def test_every_name_harvester_cloud_uses_is_checked(aws):
    names = awscheck.aws_names("lab1")
    aws.client("s3").create_bucket(Bucket=names["bucket"], CreateBucketConfiguration={"LocationConstraint": REGION})
    aws.client("iam").create_role(RoleName=names["role"], AssumeRolePolicyDocument="{}")
    ec2 = aws.client("ec2")
    ec2.create_key_pair(KeyName=names["key_pair"])
    base_image = ec2.describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
    instance = ec2.run_instances(ImageId=base_image, MinCount=1, MaxCount=1)["Instances"][0]["InstanceId"]
    ec2.create_image(InstanceId=instance, Name=names["ami"])

    clashes = awscheck.find_name_clashes(CREDS, "lab1", REGION)
    assert clashes == [
        "S3 bucket opensuse-vhd-lab1 (in this AWS account)",
        "IAM role lab1-vmimport (in this AWS account, any region)",
        f"EC2 key pair lab1-key (in {REGION})",
        f"AMI lab1-opensuse-harv-ami (in {REGION})",
    ]
    # Global names count from any region; regional ones only in the lab's region.
    assert awscheck.find_name_clashes(CREDS, "lab1", "us-east-2") == clashes[:2]
    # Other prefixes are not confused with it.
    assert awscheck.find_name_clashes(CREDS, "lab", REGION) == []


def test_a_bucket_of_another_account_is_a_clash(monkeypatch):
    class Client:
        def head_bucket(self, Bucket):
            raise ClientError({"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadBucket")

        def get_role(self, RoleName):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetRole")  # not allowed to look: skipped

        def describe_key_pairs(self, Filters):
            return {"KeyPairs": []}

        def describe_images(self, Owners, Filters):
            return {"Images": []}

    class Session:
        def __init__(self, **kwargs):
            assert kwargs["aws_access_key_id"] == CREDS["AWS_ACCESS_KEY_ID"]  # the user's own credentials

        def client(self, *args, **kwargs):
            return Client()

    monkeypatch.setattr(boto3, "Session", Session)
    assert awscheck.find_name_clashes(CREDS, "lab1", REGION) == [
        "S3 bucket opensuse-vhd-lab1 (owned by another AWS account: bucket names are global)"
    ]


def test_creating_a_lab_refuses_a_taken_prefix(settings, tfvars, monkeypatch):
    calls = []

    def taken(creds, prefix, region):
        calls.append((creds["AWS_ACCESS_KEY_ID"], prefix, region))
        return ["IAM role lab1-vmimport (in this AWS account, any region)"] if prefix == "lab1" else []

    monkeypatch.setattr(engine_module, "find_name_clashes", taken)
    with Engine(dataclasses.replace(settings, verify_credentials=True)) as e:
        e.set_aws_credentials("AKIAFAKEFAKEFAKE", "fake-secret-value")
        with pytest.raises(StudioError, match="prefix 'lab1' is already used in AWS: IAM role lab1-vmimport"):
            e.create_deployment(tfvars("lab1"))
        assert e.list() == []  # nothing registered
        assert e.create_deployment(tfvars("lab2"))
    assert calls == [("AKIAFAKEFAKEFAKE", "lab1", "eu-west-1"), ("AKIAFAKEFAKEFAKE", "lab2", "eu-west-1")]


def test_no_aws_call_without_credentials_checks(engine, tfvars, monkeypatch):
    # Tests and the demo (EP_STUDIO_SKIP_CREDS_VERIFY) never reach AWS.
    monkeypatch.setattr(engine_module, "find_name_clashes", lambda *a: pytest.fail("AWS was called"))
    assert engine.create_deployment(tfvars("lab1"))
