# Infrastructure as code (`infra/terraform`)

Terraform declares the AWS resources the application uses (today: the Kinesis
event stream) and applies them to LocalStack. There is no AWS account and no
remote state. Level 2 (a real account, plan-only, S3 state, GitHub OIDC,
least-privilege IAM) was considered and not taken; before any of it, add
`.aws/` to `.gitignore` and deny Claude reads of `~/.aws/`.

## Layout and flow

- `modules/event_stream`: the stream. `envs/local`: the provider pointed at
  LocalStack, calling the module; its `.terraform.lock.hcl` is committed.
- `make up` starts the one-shot Compose service `terraform` after LocalStack
  is healthy; `run.sh` inits and applies, then the container exits. The
  consumer waits for it (`service_completed_successfully`); the API does not
  (it starts without the stream, `/health` says `degraded`), so `smoke` and
  `e2e` start `terraform` explicitly.
- **Every target that starts the service waits for its exit code**
  (`make wait-terraform`, bounded): `up`, `smoke`, `e2e`. A stream from an
  earlier run or a half-failed apply makes `/health` say `ok` while the
  current configuration did not apply; `smoke` once passed that way (audit).
  Health waits are bounded too (`make wait-healthy`): unhealthy, exited or
  missing fails at once with the container's log, `WAIT_SECONDS` (180) at
  most otherwise.
- `make tf-plan`, `tf-apply`, `tf-drift` run through the same service, against
  the same state. `make tf-check` runs the static checks from Docker images.

## Rules

- **Never reach a real account.** Every AWS service a resource uses needs an
  endpoint override in `envs/local/providers.tf`
  (`test_every_aws_service_used_points_at_localstack` fails otherwise). The
  service has no `env_file` and dummy credentials: `.env` may hold real keys.
- **Values the application reads come from `.env` with no fallback**
  (`TF_VAR_region`, `TF_VAR_stream_name`); `envs/local` variables have no
  defaults. The LocalStack test reads the stream through the application's
  own settings and client.
- **A plan right after `make up` changes nothing** (`make tf-drift`, in the
  hook and CI). LocalStack's Kinesis ignores the tags `CreateStream` sends, so
  `default_tags` made every plan add them again; they are off in `envs/local`.
  An emulator gap is found this way, not by `validate`.
- **One Terraform version**: `TF_IMAGE` in the Makefile equals the Compose
  image, and its minor equals `required_version`. Provider versions change only
  through the lock file (`-lockfile=readonly` everywhere). The lock covers
  `linux_amd64` and `linux_arm64` only: Terraform runs only in the container.
  To upgrade: `terraform init -upgrade` and
  `terraform providers lock -platform=linux_amd64 -platform=linux_arm64` in a
  writable mount, then commit the lock.
- **Static checks run as the calling user on a read-only mount**, so they
  leave no root-owned files. Only `tf-format` mounts read-write.

## Accepted limitations

- **State outlives LocalStack.** After `make down` / `make up` the state lists
  a stream that is gone; apply's refresh notices and recreates it. A LocalStack
  restart Docker performs on its own does not rerun Terraform: the stream stays
  missing until `make up` or `make tf-apply`.
- **CI checks a clean apply and an empty plan, not recovery.** Recreation
  after a LocalStack restart was verified by hand; a regression there would
  not fail CI.
- **Creating the stream takes about 30 s**: the provider polls every 10 s
  after create, retention and encryption. Every `make up` reruns the service;
  with nothing to change it only refreshes.
- **The AWS provider is fetched once per state volume** (about 780 MB
  unpacked): once for the development stack, on every run for `make e2e`'s
  throwaway project.
- **TFLint uses only its bundled Terraform ruleset.** The AWS ruleset is a
  plugin fetched from GitHub's API, which rate-limits anonymous CI runners.
- **Dependabot updates the AWS provider, not the tool images** (`TF_IMAGE`,
  `TFLINT_IMAGE`, `TRIVY_IMAGE` in the Makefile): bump those by hand.
