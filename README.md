# LiveTour3D Worker (Official GitHub Actions Auto-Wake)

Autonomous headless Blender worker for `3Dlivetour.casewell.id`.

## Security & Supply-Chain Guarantee
- **Zero third-party GitHub Actions or Docker images**: uses only GitHub's official `actions/checkout@v4` and Canonical's official GPG-signed Ubuntu `blender` package.
- **Zero secrets in repository**: `CONVEX_SITE_URL` and `WORKER_SECRET` exist exclusively in encrypted GitHub Actions Repository Secrets.
- **No Pull Request / Fork triggers**: workflow responds strictly to `workflow_dispatch` authorized by a single-repo Fine-Grained PAT (`Actions: Read & write` only, zero code write access).
- **Zero shell interpolation**: Blender is invoked strictly via parameterized `subprocess.run([...])` argv lists.
