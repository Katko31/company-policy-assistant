variable "name" {
  description = "Stream name. The application reads the same value from KINESIS_STREAM_NAME."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-zA-Z0-9_.-]{1,128}$", var.name))
    error_message = "A Kinesis stream name is 1-128 characters: letters, digits, '_', '.', '-'."
  }
}

variable "shard_count" {
  description = "Provisioned shards. One shard takes 1 MB/s or 1000 records/s of writes, far above this service's load."
  type        = number
  default     = 1
  nullable    = false

  validation {
    condition     = var.shard_count >= 1 && floor(var.shard_count) == var.shard_count
    error_message = "shard_count must be a whole number of at least 1."
  }
}

variable "retention_period_hours" {
  description = "How long records stay readable. 24 h is the minimum (and the price floor): the consumer only has to survive a day offline."
  type        = number
  default     = 24
  nullable    = false

  validation {
    condition     = var.retention_period_hours >= 24 && var.retention_period_hours <= 8760
    error_message = "Kinesis retention is between 24 and 8760 hours."
  }
}

variable "kms_key_id" {
  description = "KMS key for server-side encryption. The AWS-managed key costs nothing extra; a customer-managed key adds control over rotation and access, and a key policy to maintain."
  type        = string
  default     = "alias/aws/kinesis"
  nullable    = false
}

variable "tags" {
  description = "Tags for the stream, in addition to the provider's default tags."
  type        = map(string)
  default     = {}
  nullable    = false
}
