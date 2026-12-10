output "stream_name" {
  description = "The event stream's name."
  value       = module.event_stream.name
}

output "stream_arn" {
  description = "The event stream's ARN."
  value       = module.event_stream.arn
}
