# Contributing Guideline

Thanks for contributing to this project!

Please follow the [Code of Conduct](CODE_OF_CONDUCT.md).

New to the code? Start from [docs/repository-structure.md](docs/repository-structure.md) (a map of the
repository) and [docs/testing.md](docs/testing.md) (what the tests check and how to add one).

## Important: Issue required before any Pull Request

Before opening a Pull Request, you MUST open an issue first.

The issue is required to:
- describe the problem or feature request
- allow discussion before implementation
- avoid uncoordinated or duplicated work

Pull Requests without a related issue may be closed.

## Contributions

Contributions are not limited to code. Issues, feedback, and feature suggestions are welcome.

## Pull Request Guidelines

Each PR should address a single issue.

Keep PRs small and focused to make review easier.

For large changes, multiple logical commits are allowed.

A PR that changes the behaviour of the Studio must:
- keep the test suite green (`.venv/bin/pytest -q`, also run by the **Tests** check on the PR);
- add or update tests for the new behaviour (see [docs/testing.md](docs/testing.md#adding-a-test));
- update the documentation it affects (`README.md`, `docs/`).

Never include secrets or personal data: AWS keys, tfvars with real values, kubeconfig files
(`*-kubeconfig.yml`), the Studio master key, real account IDs or public IPs in examples.

## Commit Requirements (DCO / Signed-off-by)

All commits must include a Signed-off-by trailer.

Use:

```sh
git commit -s -m "meaningful commit message"
```

Pull Requests are checked for the sign-off: missing Signed-off-by will fail checks
(see [Continuous integration](docs/testing.md#continuous-integration-github-actions)).

This ensures compliance with the Developer Certificate of Origin (DCO).

## Workflow

1. Fork the repository
2. Open an issue describing your change
3. Clone the repository
   ```sh
   git clone https://github.com/glovecchi0/suse-ep-studio.git
   cd suse-ep-studio
   ```

4. Add your fork remote
   ```sh
   git remote add mycopy <your-fork-url>
   ```

5. Create a feature branch
   ```sh
   git checkout -b feature-branch-name
   ```

6. Set up the development environment (Python ≥ 3.12, Terraform, git)
   ```sh
   python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
   ```

7. Make your changes

8. Run the tests (a few seconds, no AWS needed)
   ```sh
   .venv/bin/pytest -q
   ```

9. (UI changes) Check them in the demo (`studio web` without GitHub settings is always a demo):
   fake Terraform, no AWS, no costs, data in `~/.ep-studio-dev`
   ```sh
   scripts/dev-ui.sh
   ```
   then open <http://127.0.0.1:8080> and log in through the fake GitHub (`alice`, `bob`: users;
   `carol`: admin). For pages that depend on the user, check them as a user and as an admin.

10. (Optional, for lifecycle changes) Validate on a real AWS account with your own credentials:
    deploy a lab, check it, destroy it, and check the AWS console for leftovers
    (see [docs/getting-started.md](docs/getting-started.md)).

11. Commit changes
    ```sh
    git commit -s -m "meaningful message"
    ```

12. Push to your fork
    ```sh
    git push mycopy feature-branch-name
    ```

13. Open a Pull Request linked to the issue

## Review & Merge Policy

- PRs require at least one approval
- Prefer "Rebase and merge" for single-commit PRs
- Use "Create merge commit" for multi-commit PRs
- Squash commits if needed before merge
