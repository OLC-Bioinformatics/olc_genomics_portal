# Developer guide

## Prerequisites

- Docker Engine or Docker Desktop with Docker Compose v2.
- Access to a deployment-specific `env` file from the portal maintainers.
  Never commit `env` or `.env` files, and do not use production credentials for
  local development unless explicitly authorized.
- Access to the FoodPort GitHub repository and any Azure DevOps resources
  needed for the task.

The default Compose file is deployment-oriented. Use the local overlay for
editable source code and development server settings:

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build
```

Check service state and logs with:

```bash
docker compose ps
docker compose logs -f web
```

Stop the local stack without deleting named data volumes:

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml down
```

Do not use `docker compose down -v` unless you intend to delete persistent
service data.

## Service map

| Service | Responsibility |
|---|---|
| `nginx` | Public HTTP/HTTPS entry point and static-file serving. |
| `web` | Django portal pages and API endpoints. |
| `celeryworker`, `celerybeat`, `redis`, `flower` | Background jobs, scheduled work, queue/broker, and task monitoring. Flower is unauthenticated by default; do not expose it publicly. |
| `batch` | Azure Batch job submission, monitoring, cancellation, and pool operations. |
| `storage` | Azure Blob operations and short-lived transfer URLs. |
| `redmine`, `mariadb` | Redmine and its database. |
| `rag`, `rag-db` | Retrieval API and its PostgreSQL/pgvector database. |

Portal and Celery workflows use the internal Batch and Storage APIs for
provider operations. See the [backend implementation overview](BACKEND_IMPLEMENTATION.md)
for provider boundaries and service ownership.

## Azure Batch managed identity on a VM

The internal `batch` service authenticates to Azure Batch with the VM's
system-assigned managed identity. The identity must be enabled on the VM and
granted the **Azure Batch Data Contributor** role on the Azure Batch account
configured by `BATCH_ACCOUNT_URL`. This role allows FoodPort to manage Batch
pools and jobs without granting access to modify the Batch account itself.

The same identity also needs the **Compute Gallery Image Reader** role on the
Azure Compute Gallery that contains the image version configured for the
analysis (for example, `VM_IMAGE` for COWBAT). This is separate from the Batch
account role and allows Azure Batch to read the gallery image while creating
a pool.

For pools attached to a virtual network, the identity also needs
`Microsoft.Network/virtualNetworks/subnets/join/action` on the subnet
configured by `BATCH_ACCOUNT_SUBNET`. Check effective direct and inherited
role assignments before adding another role. In the current dev setup,
**Virtual Machine Contributor** at the subnet scope provides this permission;
the role also includes other actions. **Network Contributor** at the subnet
scope is another, broader option where permitted. The current CFIA ABAC
condition excludes Network Contributor. Prefer a custom role limited to the
required subnet read and join actions when practical.

An assignment has both a **scope** and a **member**. If organizational policy
requires subscription scope, the assignment is inherited by resources under
that subscription, but the member must still be the VM's system-assigned
identity. A VM does not receive a role merely because it belongs to the
subscription. Subscription scope grants the selected role across the
subscription, so use a narrower scope when policy permits.

In the Azure portal:

1. Open the VM and select **Identity > System assigned**.
2. Set **Status** to **On** and select **Save**. Note the identity's object
   (principal) ID.
3. Open the Azure Batch account identified by `BATCH_ACCOUNT_URL`, then select
   **Access control (IAM) > Add role assignment**.
4. Choose **Azure Batch Data Contributor**, select the VM's system-assigned
   managed identity, and complete the assignment.
5. Open the Compute Gallery containing the configured VM image, select
   **Access control (IAM) > Add role assignment**, and assign
   **Compute Gallery Image Reader** to the same identity.
6. Open the virtual network and subnet configured by `BATCH_ACCOUNT_SUBNET`,
   then grant the same identity `Microsoft.Network/virtualNetworks/subnets/join/action`.
   In the current dev setup this is provided by **Virtual Machine Contributor**
   assigned at the subnet scope. That role grants additional actions; prefer a
   custom role limited to subnet read and join if available and approved. If
   the organization requires subscription scope, assign the role at that
   scope, but still select the VM identity as the member.

The same setup can be performed with Azure CLI. Sign in as an operator with
permission to update the VM and create role assignments. Activate the
operator's PIM **Role Based Access Control Administrator** role before creating
assignments if required. Activation is only needed for the role-assignment
operations; it is not needed for Batch jobs to run, and ABAC conditions still
apply. In the current CFIA subscription, the operator condition excludes
**Network Contributor** and **Role Based Access Control Administrator**;
**Azure Batch Data Contributor**, **Compute Gallery Image Reader**, and
**Virtual Machine Contributor** are permitted for service-principal members.

Set these values for the target resources; the VM and Batch account can be in
different resource groups:

```bash
VM_RESOURCE_GROUP="resource-group-containing-vm"
VM_NAME="foodport-vm"
BATCH_RESOURCE_GROUP="resource-group-containing-batch-account"
BATCH_ACCOUNT_NAME="foodport-batch"

az vm identity assign \
  --resource-group "$VM_RESOURCE_GROUP" \
  --name "$VM_NAME"

VM_PRINCIPAL_ID=$(az vm show \
  --resource-group "$VM_RESOURCE_GROUP" \
  --name "$VM_NAME" \
  --query identity.principalId -o tsv)

BATCH_ACCOUNT_SCOPE=$(az batch account show \
  --resource-group "$BATCH_RESOURCE_GROUP" \
  --name "$BATCH_ACCOUNT_NAME" \
  --query id -o tsv)

az role assignment create \
  --assignee-object-id "$VM_PRINCIPAL_ID" \
  --assignee-principal-type ServicePrincipal \
  --role "Azure Batch Data Contributor" \
  --scope "$BATCH_ACCOUNT_SCOPE"
```

For each Compute Gallery used by a FoodPort analysis, assign image-read access
to that same principal at the gallery's resource scope:

```bash
IMAGE_GALLERY_SCOPE="/subscriptions/<subscription-id>/resourceGroups/<gallery-resource-group>/providers/Microsoft.Compute/galleries/<gallery-name>"

az role assignment create \
  --assignee-object-id "$VM_PRINCIPAL_ID" \
  --assignee-principal-type ServicePrincipal \
  --role "Compute Gallery Image Reader" \
  --scope "$IMAGE_GALLERY_SCOPE"
```

For a pool subnet, assign the network role at that subnet's resource scope:

```bash
SUBNET_SCOPE="/subscriptions/<subscription-id>/resourceGroups/<network-resource-group>/providers/Microsoft.Network/virtualNetworks/<virtual-network-name>/subnets/<subnet-name>"

az role assignment create \
  --assignee-object-id "$VM_PRINCIPAL_ID" \
  --assignee-principal-type ServicePrincipal \
  --role "Virtual Machine Contributor" \
  --scope "$SUBNET_SCOPE"
```

If organizational policy requires subscription-level assignments, use
`--scope "/subscriptions/<subscription-id>"` for each assignment instead of
the resource-specific scope shown above. The role then applies to all
matching resources under the subscription; the member must remain
`"$VM_PRINCIPAL_ID"`.

Confirm that the VM identity has a principal ID and that its role assignment
is scoped to the Batch account used by `BATCH_ACCOUNT_URL`, and that its
gallery and subnet roles are scoped to the resources used by the analysis.
The example subnet role is the one currently used by the dev VM; it includes
the required join action but is broader than a custom role granting only the
necessary subnet actions. Allow time for new role assignments to propagate
before retrying an integration run. FoodPort currently creates
`ManagedIdentityCredential` without a client ID, so attaching a user-assigned
managed identity alone will not make the Batch service use it.

The operator's activated **Role Based Access Control Administrator** role is
needed only when that operator creates or changes role assignments; it is not
needed for Batch jobs to run. The assignments are evaluated for the VM's
managed identity and persist after the operator's activation ends. If the VM
is deleted and recreated, its system-assigned identity changes and the grants
must be made to the new principal ID.

The Dev deployment pipeline uses the Azure DevOps service connection
`CFDC-FoodPort-managed-identity` for non-interactive Azure authentication; it
does not use the operator's `az login` session. The pipeline currently does
not create these runtime role assignments. To automate them, the service
connection itself must be authorized to create the specific role assignments
at the required scopes, subject to Azure RBAC/ABAC conditions. The current
service connection does not have subscription-level role assignments or
transitive group membership, so it cannot currently create subscription-level
assignments. See the [deployment guide](deployment.md).

## Tests and dependency locks

Use the isolated test database and test commands in the [testing
guide](testing.md). Regular automated tests do not connect to production
databases or submit jobs to Azure resources. The separately documented,
opt-in Batch integration tests submit real jobs to the configured Batch
service and have additional safeguards.

Python dependency inputs are `.in` files and lock files are generated `.txt`
files. Regenerate and check them with:

```bash
bash utility/compile_python_requirements.sh
bash utility/compile_python_requirements.sh --check
```

Use Python 3.14 for the portal and Storage locks and Python 3.12 for the Batch
and RAG locks.

The `Refresh Dependabot requirement locks` GitHub Actions workflow regenerates
both lock groups and commits any resulting lockfile changes to same-repository
Dependabot pull requests. The regular CI freshness check remains the safeguard
for all other dependency changes.

## Branch and pull-request workflow

Create feature branches from `dev`:

```bash
git switch dev
git pull --ff-only origin dev
git switch -c my-feature-branch
```

Push a feature branch and open a pull request targeting `dev` for CI feedback.
Promote tested changes to `main` with a pull request; both `dev` and `main`
require a passing `Foodport-CI` check. The `foodport` branch is reserved for
production-VM hotfix validation. Bring any hotfix back to `dev` and `main` so
it is not lost in later promotions.

### Push a branch from the dev VM with GitHub CLI

The Dev pipeline's remote-VM bootstrap installs GitHub CLI (`gh`) when
`bootstrapRemoteVm=true` (the default). It installs the client only; it does
not log in to GitHub or store an operator's credentials. If bootstrapping is
skipped, install `gh` separately before using these steps.

Check or start a browser-based login:

```bash
gh auth status --hostname github.com
gh auth login --hostname github.com --git-protocol https --web
```

Complete the browser approval or enter the one-time code shown by `gh`. The
token is stored by GitHub CLI in the system credential store when available;
otherwise it may be stored in `gh`'s configuration directory. Do not copy
tokens or one-time codes into chat, scripts, or command-line arguments. To
remove the GitHub CLI login after pushing, run `gh auth logout --hostname
github.com`.

To push the current branch to a review branch without permanently changing
Git's credential-helper configuration, use the GitHub CLI helper for that
command only:

```bash
git -c credential.helper= \
  -c credential.helper='!gh auth git-credential' \
  push https://github.com/OLC-Bioinformatics/olc_genomics_portal.git \
    HEAD:refs/heads/<review-branch>
```

Open a pull request from `<review-branch>` into `dev`; don't push directly to
protected branches. GitHub authentication is separate from commit authorship:
the push does not change author names or email addresses already recorded in
commits.

To enable the repository's local guard against committing directly on `main`,
run this once in each clone:

```bash
git config --local core.hooksPath .githooks
```

The hook is tracked, but Git does not automatically enable repository hooks
from a clone. It also rejects commits from detached `HEAD`; it is a local
accident-prevention measure, while GitHub branch protection remains the
authoritative remote safeguard.

For pipeline operation and deployment-specific configuration, see the
[deployment guide](deployment.md).
