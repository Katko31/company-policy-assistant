# The analytics event stream: the API publishes one event per chat request, the
# consumer writes them to Parquet.
#
# Infrastructure, not application state: the application never creates the
# stream it writes to. An API that could create streams would need permissions
# it should never have in a real account, and would hide a missing stream
# instead of reporting it (/health says "degraded").

resource "aws_kinesis_stream" "this" {
  name             = var.name
  shard_count      = var.shard_count
  retention_period = var.retention_period_hours

  # Events carry ids, counts and model names, never text; encryption at rest is
  # still the default worth having, and the AWS-managed key is free.
  encryption_type = "KMS"
  kms_key_id      = var.kms_key_id

  # Explicit rather than the provider's default: on-demand bills per GB with a
  # higher floor, and this load fits one provisioned shard many times over.
  stream_mode_details {
    stream_mode = "PROVISIONED"
  }

  tags = var.tags
}
