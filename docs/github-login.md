# GitHub login: setup and first login

How to turn on the GitHub login of `studio web`, step by step, from an empty GitHub organisation to
your first login. For what the login does and the roles, see
[README → Login](../README.md#login-github).

Ways to run `studio web`, all available at any time:

| Mode | How | For |
|---|---|---|
| **Demo** | `studio web` with no `EP_STUDIO_GITHUB_*` variable in the shell (no login), or `scripts/dev-ui.sh` (fake GitHub login) | showing the UI or working on it: fake Terraform, no AWS, no costs, nothing real is created, separate data in `~/.ep-studio-dev` |
| **GitHub login** | `studio web` with the 3 variables below | the real workflow: several people, each with their own labs and AWS credentials |

Without the web UI, the CLI (`studio deploy`, ...) always works for real, as the local user.

## 1. The organisation (once)

The organisation decides who may log in. Its name is public (`github.com/<org>`): avoid names that
look like an official company account.

1. On github.com: your profile picture → **Your organizations** → **New organization**.
2. Plan: **Free**.
3. **Organization name**: e.g. `my-studio-lab`. **Contact email**: one you read. **This
   organization belongs to**: *My personal account*.
4. Verification, terms, **Next**. Skip *Add organization members*: people are added to the teams.

You are its **Owner**.

## 2. The two teams (once)

The names must be exactly these (they are the Studio defaults; other names need
`EP_STUDIO_GITHUB_TEAM` / `EP_STUDIO_GITHUB_ADMIN_TEAM`).

1. `github.com/<org>` → **Teams** → **New team**.
2. **Team name** `studio-admins`, visibility **Visible**, notifications **Disabled** → **Create team**.
3. Again: **Team name** `studio-users`, same choices → **Create team**.
4. GitHub adds the creator to each team as *maintainer*. Stay in `studio-admins`; you may remove
   yourself from `studio-users` (**Members** → menu → **Remove from team**). Being in both is harmless:
   admin wins.

Adding people later: invite them to the organisation and put them in **one** team. Until they
**accept the invitation** GitHub reports them as *pending* and the Studio refuses their login.

## 3. The OAuth App (once)

1. `github.com/<org>` → **Settings** (of the organisation) → **Developer settings** → **OAuth Apps**
   → **New OAuth App**.
2. Fill in:

   | Field | Value |
   |---|---|
   | Application name | e.g. `EP Studio (local)`: shown on GitHub's *Authorize* page |
   | Homepage URL | `http://127.0.0.1:8080` |
   | Authorization callback URL | `http://127.0.0.1:8080/auth/callback` |
   | Enable Device Flow | not ticked |

3. **Register application**. The **Client ID** is on the page.
4. **Generate a new client secret**: GitHub shows it **once**. Save it in your password manager.
   Never in a file of a repository, never in a chat or a ticket.

An app created inside the organisation needs no "third-party access" approval from it.

## 4. Start the Studio with the login (every time)

From the repository, in a new shell:

```bash
cd ~/suse/suse-ep-studio && source .venv/bin/activate
```

Optional, the first time on an existing `~/.ep-studio`: a copy of the database. The login adds a
table and two columns and deletes nothing, but a copy costs nothing.

```bash
cp ~/.ep-studio/studio.db ~/.ep-studio/studio.db.bak-before-login
```

The three values. For the last two, paste and press Enter: the secret stays invisible.

```bash
export EP_STUDIO_GITHUB_ORG=<your-org>
```

```bash
read -r EP_STUDIO_GITHUB_CLIENT_ID && export EP_STUDIO_GITHUB_CLIENT_ID
```

```bash
read -rs EP_STUDIO_GITHUB_CLIENT_SECRET && export EP_STUDIO_GITHUB_CLIENT_SECRET
```

```bash
studio web
```

```
SUSE EP Studio UI on http://127.0.0.1:8080  (GitHub login, org <your-org>; Ctrl-C to stop)
```

Then:

1. Open **`http://127.0.0.1:8080`**: exactly this, not `localhost`. The address must match the
   callback URL of the app.
2. **Log in with GitHub** → on GitHub **Authorize** *EP Studio (local)* (asked only the first time;
   permission *Read org and team membership*).
3. Back in the Studio: top right **@your-login**, with the **admin** badge if you are in
   `studio-admins`.

As a GitHub user you have your own workspace: save your AWS credentials in **Cloud credentials**
(they are separate from the CLI's ones), and the labs created with the CLI (user `local`) are not
listed. Admins see them with *all users*.

Stop with Ctrl-C. To go back to the demo in the same shell:

```bash
unset EP_STUDIO_GITHUB_ORG EP_STUDIO_GITHUB_CLIENT_ID EP_STUDIO_GITHUB_CLIENT_SECRET
```

## Troubleshooting

| What you see | Likely cause |
|---|---|
| *The redirect_uri is not associated with this application* (on GitHub) | you opened `localhost` instead of `127.0.0.1`, or the callback URL of the app is not `http://127.0.0.1:8080/auth/callback` |
| *@login is not a member of the studio-users or studio-admins team* | team named differently, invitation not accepted yet, or you are in no team |
| *GitHub refused the login (incorrect_client_credentials)* | client id or secret pasted wrong: Ctrl-C, repeat the two `read`, `studio web` |
| *The login link expired or was not started here* | the login took more than 10 minutes, or the page was opened from an old link: log in again |
| `error: GitHub login is half configured` | one of the 3 variables is missing in this shell |
| `error: refusing to listen on ...` | `--host` other than localhost in the demo: the demo is for this machine only |
| a yellow **DEMO** banner on every page | the 3 variables are not set in the shell where you ran `studio web`: nothing you do there is real |

## Someone must lose access now

Remove them from the team on GitHub (effective at their next login), then close their sessions:

```bash
studio sessions --revoke <login>
```
