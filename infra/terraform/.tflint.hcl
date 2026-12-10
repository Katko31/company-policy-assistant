# TFLint with its bundled Terraform ruleset, every rule on: naming, documented
# and typed variables and outputs, pinned providers, unused declarations.
#
# The AWS ruleset (instance types, invalid values) is a plugin downloaded from
# GitHub at `tflint --init`, through an API that rate-limits anonymous callers
# on CI runners' shared addresses. For one Kinesis stream it adds little that
# `terraform validate` and the provider schema do not already catch.
config {
  call_module_type = "local"
}

plugin "terraform" {
  enabled = true
  preset  = "all"
}
