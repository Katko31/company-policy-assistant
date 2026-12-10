# No defaults: Compose passes every value from .env, as it does to the
# application, so the stream cannot be created under a name or in a region the
# application never looks at.

variable "region" {
  description = "AWS region; the application's AWS_REGION."
  type        = string
  nullable    = false
}

variable "stream_name" {
  description = "Event stream name; the application's KINESIS_STREAM_NAME."
  type        = string
  nullable    = false
}

variable "localstack_endpoint" {
  description = "LocalStack's URL as seen from the Terraform container."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^https?://", var.localstack_endpoint))
    error_message = "localstack_endpoint must be an http(s) URL."
  }
}
