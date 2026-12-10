#!/bin/sh
# Entry point of the `terraform` Compose service: init, then the given command.
#
#   docker compose run --rm terraform plan        (make tf-plan)
#   docker compose run --rm terraform apply ...   (make tf-apply; the default)
#
# The configuration is mounted read-only. Everything Terraform writes goes to
# the `terraform-state` volume at /state: the state file (-backend-config) and
# the provider plugins (TF_DATA_DIR, set by Compose). -lockfile=readonly makes
# init fail rather than rewrite the committed .terraform.lock.hcl.
set -eu

terraform init -input=false -lockfile=readonly \
    -backend-config="path=/state/terraform.tfstate" >/dev/null
exec terraform "$@"
