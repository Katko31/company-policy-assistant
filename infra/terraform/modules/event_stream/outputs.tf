output "name" {
  description = "Stream name, for the application's KINESIS_STREAM_NAME."
  value       = aws_kinesis_stream.this.name
}

output "arn" {
  description = "Stream ARN, for IAM policies that grant put or read access."
  value       = aws_kinesis_stream.this.arn
}
