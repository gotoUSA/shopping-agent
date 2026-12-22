# What the deploy workflow needs: see the head of .github/workflows/deploy.yml.
output "site_address" {
  value = local.site_address
}

output "deploy_role_arn" {
  description = "Contains the account number: goes in a GitHub secret, not a variable."
  value       = aws_iam_role.deploy.arn
  sensitive   = true
}

output "instance_id" {
  value = aws_instance.server.id
}

output "bucket" {
  value = aws_s3_bucket.data.bucket
}
