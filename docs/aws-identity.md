# A long-lived AWS identity for the Studio

Each user creates the Studio's AWS access **in their own AWS account**: labs keep running on their own
budget, and nobody acts with someone else's credentials.

## Why

The temporary SSO keys (`ASIA…`) expire after a few hours, and the AWS portal does not say when. When
they expire:

- an apply stops halfway;
- the auto-destroy of an expired lab cannot run, so the lab stays on and keeps costing.

An IAM user with an access key (`AKIA…`) does not expire. The Studio accepts both kinds of key, and says
which one is saved:

- on the **Credentials** page, with a warning for temporary keys;
- in `studio creds status` (`Kind:`);
- in `GET /api/credentials` (`"kind": "temporary"` or `"long-lived"`).

The Studio keeps **one key per user**: saving one (in the page, the CLI or the API) replaces the one in use,
for all your labs from their next operation. The page shows which one is in use (*Key in use for your labs*)
and who AWS says it is: `…:user/ep-studio` for the IAM user, `…:assumed-role/…` for SSO keys. Exported
variables in your own shell matter only at the moment you save them with `studio creds set --from-env`.

A key that does not expire, kept on a server, must be able to do as little as possible: that is what
the two policies below are for.

## The two policies

Each file has the name its policy gets in AWS:

| File (and policy name in AWS) | Attached to | What it is |
|---|---|---|
| `ep-studio-key-policy.json` | the IAM user `ep-studio` | what the key may do |
| `ep-studio-vmimport-boundary.json` | **nobody** (the Studio puts it on the labs' VM Import roles) | the limit of those roles |

Both files are in [`src/ep_studio/static/`](../src/ep_studio/static/) and can be downloaded from the
Studio's **Credentials** page.

### The key's policy: [`ep-studio-key-policy.json`](../src/ep_studio/static/ep-studio-key-policy.json)

It allows only what harvester-cloud does for a lab, and what the Studio checks before creating one.

| Part | Allowed |
|---|---|
| EC2, everything | only in the Studio's regions: `eu-central-1`, `eu-west-1`, `us-east-1`, `us-east-2`, `us-west-2` |
| EC2 reads (`Describe*`) | yes |
| launching instances | only the types harvester-cloud uses (`m8i.4xlarge`, `m8i.8xlarge`, `m8i.16xlarge`), and only tagged `Workload=harvester` |
| creating volumes, VPC, subnet, security group, internet gateway | only tagged `Workload=harvester` when created; subnets and security groups only inside such a VPC |
| creating route table, Elastic IP, key pair, imported snapshot, AMI | yes (harvester-cloud does not tag them) |
| tags | only while creating a resource, plus on the lab's AMI (harvester-cloud tags it in a second call) |
| stopping, deleting, changing the firewall of instances, volumes, VPCs, subnets, gateways and security groups | only those tagged `Workload=harvester` |
| deleting route tables, Elastic IPs, key pairs, AMIs and snapshots | yes: AWS cannot limit these by tag, because harvester-cloud does not tag them |
| S3 | only buckets `opensuse-vhd-*` and their objects |
| IAM | only roles named `*-vmimport`; creating one, or writing its policy, **only with the boundary below** |
| spot instances | creating, once, the role AWS uses for spot (`AWSServiceRoleForEC2Spot`) |
| assuming any IAM role (`sts:AssumeRole…`) | **explicitly denied** |

So, with this key:

- other instances, volumes, networks and firewalls of the account cannot be stopped, deleted or opened;
- no GPU or other machine types can be started;
- the key cannot give itself more rights.

### The limit of the VM Import role: [`ep-studio-vmimport-boundary.json`](../src/ep_studio/static/ep-studio-vmimport-boundary.json)

For every lab, harvester-cloud creates an IAM role (`<prefix>-vmimport`). AWS VM Import uses it to read
the openSUSE image from the bucket and turn it into a snapshot. Creating roles is a powerful right: with
a role of its own, a key could give itself any permission. AWS can limit the *name* of a role a key
creates, but not what goes in its policy.

A **permissions boundary** closes that:

- **The boundary policy.** It is a policy, `ep-studio-vmimport-boundary`, that each user creates once.
  It caps what a role can do, whatever is written in the role's own policy: here, read the
  `opensuse-vhd-*` buckets and the snapshot/image actions of VM Import, in the Studio's regions.
- **The Studio applies it.** Before every Terraform run, the Studio gives harvester-cloud's role this
  boundary. It does so without changing harvester-cloud's code: it adds an
  `ep_studio_boundary_override.tf` file, which Terraform merges into the role. You can see this in the
  log, as `# VM Import role limited by the permissions boundary ...`.
- **The key's policy requires it.** It allows `CreateRole` and `PutRolePolicy` only when the role has
  exactly this boundary of the same account. Changing or removing the boundary is not allowed.

So even a stolen key can only create roles that read an image bucket and make snapshots.

The boundary is used **only with an IAM user's key** (`AKIA…`, no session token), in the web UI, in
the CLI and in the Jobs alike. It guards a key that does not expire and is kept on a server. With SSO keys
nothing changes: they expire within hours, whoever holds them can create roles anyway, and the role is
created as harvester-cloud does. You can use both on the same lab:

- a lab created with SSO keys gets the boundary at its next apply with the IAM user's key;
- a lab created with the IAM user's key loses it at an apply with SSO keys.

With an IAM user's key and no boundary policy in the account, the apply fails within a minute, and the
Studio's error says to create it.

**Do not attach the boundary policy to the user** (neither as a permission nor as the user's own
boundary): it only has to exist in the account, the Studio puts it on the VM Import roles.

`EP_STUDIO_VMIMPORT_BOUNDARY` sets another policy name. Set to empty, it turns the boundary off, and
the role is created as harvester-cloud does. The key's policy then refuses to create it.

### What it still allows

- **Untagged resources**: route tables, Elastic IPs, key pairs, AMIs and snapshots of the five regions
  can be deleted, because harvester-cloud does not tag them. Tagging them in harvester-cloud would let
  the policy limit these too.
- **EC2 inventory**: the five regions can be read (`Describe*`), including resources that are not
  labs.

## Creating it (AWS console, once per user)

1. **The boundary** (needed only for this IAM user). **IAM → Policies → Create policy → JSON**:
   - paste [`ep-studio-vmimport-boundary.json`](../src/ep_studio/static/ep-studio-vmimport-boundary.json);
   - **Next**, name the policy like the file, exactly `ep-studio-vmimport-boundary`, **Create policy**;
   - attach it to nobody.
2. **The key's policy.** **IAM → Policies → Create policy → JSON**:
   - paste [`ep-studio-key-policy.json`](../src/ep_studio/static/ep-studio-key-policy.json);
   - **Next**, name the policy like the file, `ep-studio-key-policy`, **Create policy**.

   Both must be policies of their own (*managed*, up to 6144 characters). The key's policy cannot be an
   *inline* policy written on the user (**Add permissions → Create inline policy**): inline ones stop at
   2048 characters, and this one is about 5800.
3. **The user.** **IAM → Users → Create user**:
   - name `ep-studio`;
   - **no** console access;
   - **Attach policies directly**: `ep-studio-key-policy`, and only it;
   - **Create user**.

   If the user exists already, use **Add permissions → Attach policies directly** instead.
4. **The key.** Open the user → **Security credentials** → **Create access key**:
   - use case *Third-party service* (or *Application running outside AWS*), confirm;
   - description `ep-studio`.

   AWS shows the secret key **once**: keep it in your password manager.
5. **Save it in the Studio** as usual, without a session token. Either:
   - web UI → **Credentials**, paste the two lines

     ```
     export AWS_ACCESS_KEY_ID="AKIA..."
     export AWS_SECRET_ACCESS_KEY="..."
     ```

   - or from a shell where the two variables are set: `studio creds set --from-env`.

   The Studio checks them with AWS before saving.

To have AWS check the policies before using them (with your usual SSO profile):

```bash
aws accessanalyzer validate-policy --policy-type IDENTITY_POLICY --policy-document file://src/ep_studio/static/ep-studio-key-policy.json
```

```bash
aws accessanalyzer validate-policy --policy-type IDENTITY_POLICY --policy-document file://src/ep_studio/static/ep-studio-vmimport-boundary.json
```

An empty `findings` list means AWS has nothing to say.

## Looking after the key

- Rotate it every ~90 days:
  1. create the second access key (IAM allows two);
  2. save it in the Studio;
  3. deactivate, then delete, the old one.
- Leaving the team or stopping using the Studio: delete the access key in IAM, and the credentials in
  the Studio.
- The key is stored encrypted in the Studio, like the SSO keys (see
  [storage-lifecycle](storage-lifecycle.md)). It reaches only the Terraform Jobs of your own labs.

## If an apply fails with AccessDenied

harvester-cloud follows `main`, and a new resource there may need a permission this policy does not
give. The Terraform error names it (`not authorized to perform: ec2:SomeAction`): add it to the policy
in IAM (and here), then retry the apply.

If harvester-cloud renames or moves its VM Import role, the Studio stops before Terraform with
*harvester-cloud changed: no aws_iam_role.vmimport…*. The Studio must then be updated.
