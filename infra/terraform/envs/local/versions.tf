terraform {
  # Terraform runs from a pinned Docker image (TF_IMAGE in the Makefile and the
  # `terraform` service in docker-compose.yml); this only refuses an older CLI.
  required_version = ">= 1.17, < 2.0"

  required_providers {
    aws = {
      source = "hashicorp/aws"
      # The exact version and its checksums are in .terraform.lock.hcl, which
      # is committed; init runs with -lockfile=readonly, so an upgrade is an
      # explicit change to that file, never a side effect of a run.
      version = "~> 6.0"
    }
  }

  # Local state, on the `terraform-state` Compose volume. The path is given at
  # init (-backend-config) by infra/terraform/run.sh, so this directory, mounted
  # read-only, never holds state. Throwaway by design: everything it describes
  # lives in LocalStack, which keeps nothing between restarts either.
  backend "local" {}
}
