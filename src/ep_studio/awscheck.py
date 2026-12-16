"""Before a lab is created: are the AWS names harvester-cloud will use for its prefix already taken?

harvester-cloud (modules/aws/ec2) names some resources after the lab's `prefix`, and AWS refuses a
second one with the same name. Without this check the apply fails minutes later, half-way through:

| Resource | Name | Unique in |
|---|---|---|
| S3 bucket (the openSUSE disk image) | `opensuse-vhd-<prefix>` | **all of AWS**, every account |
| IAM role (VM import) | `<prefix>-vmimport` | the AWS account, every region |
| EC2 key pair | `<prefix>-key` | the account, the lab's region |
| AMI | `<prefix>-opensuse-harv-ami` | the account, the lab's region |

The Studio's own database only knows the labs of the same user; this asks AWS, with the user's
credentials, so it also sees labs of colleagues on the same account, labs made outside the Studio
and leftovers of a destroy that failed. Read-only calls; a check AWS does not allow (missing
permission, network) is skipped: the apply would report the problem anyway.
"""

from __future__ import annotations

from collections.abc import Mapping


def aws_names(prefix: str) -> dict[str, str]:
    return {
        "bucket": f"opensuse-vhd-{prefix}",
        "role": f"{prefix}-vmimport",
        "key_pair": f"{prefix}-key",
        "ami": f"{prefix}-opensuse-harv-ami",
    }


def find_name_clashes(creds: Mapping[str, str], prefix: str, region: str) -> list[str]:
    """What already uses the names of `prefix` (empty list: all free). One readable line per clash."""
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError

    session = boto3.Session(
        aws_access_key_id=creds["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=creds["AWS_SECRET_ACCESS_KEY"],
        aws_session_token=creds.get("AWS_SESSION_TOKEN"),
    )
    config = Config(connect_timeout=10, read_timeout=15, retries={"max_attempts": 2})
    names = aws_names(prefix)
    clashes: list[str] = []

    def code(exc: ClientError) -> str:
        return str(exc.response.get("Error", {}).get("Code", ""))

    try:
        session.client("s3", region_name=region, config=config).head_bucket(Bucket=names["bucket"])
        clashes.append(f"S3 bucket {names['bucket']} (in this AWS account)")
    except ClientError as exc:
        if code(exc) in ("403", "AccessDenied", "Forbidden"):
            clashes.append(f"S3 bucket {names['bucket']} (owned by another AWS account: bucket names are global)")
        elif code(exc) in ("301", "PermanentRedirect"):
            clashes.append(f"S3 bucket {names['bucket']} (in another region)")
    except BotoCoreError:
        pass

    try:
        session.client("iam", config=config).get_role(RoleName=names["role"])
        clashes.append(f"IAM role {names['role']} (in this AWS account, any region)")
    except (ClientError, BotoCoreError):
        pass  # NoSuchEntity: free; AccessDenied: not allowed to look

    ec2 = session.client("ec2", region_name=region, config=config)
    try:
        if ec2.describe_key_pairs(Filters=[{"Name": "key-name", "Values": [names["key_pair"]]}])["KeyPairs"]:
            clashes.append(f"EC2 key pair {names['key_pair']} (in {region})")
    except (ClientError, BotoCoreError):
        pass
    try:
        if ec2.describe_images(Owners=["self"], Filters=[{"Name": "name", "Values": [names["ami"]]}])["Images"]:
            clashes.append(f"AMI {names['ami']} (in {region})")
    except (ClientError, BotoCoreError):
        pass
    return clashes
