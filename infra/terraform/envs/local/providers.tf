# The AWS provider pointed at LocalStack. Nothing here can reach a real account:
#
# - every service this configuration uses has an endpoint override, and the
#   endpoint variable has no default, so a run without it fails at plan time;
# - the credentials are LocalStack's dummy ones, set by the Compose service,
#   which has no env_file: real keys in .env never reach this process.
#
# The skip_* flags stop the provider from calling STS and the EC2 metadata
# service to discover an account that does not exist.

provider "aws" {
  region = var.region

  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true

  endpoints {
    kinesis = var.localstack_endpoint
  }

  # No default_tags here. LocalStack's Kinesis ignores the tags CreateStream
  # sends, so the first apply never converged: every later plan wanted to add
  # them again (`make tf-drift` caught it). A real account takes them, and
  # an environment for one would set them here.
}
