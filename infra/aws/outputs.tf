output "cloudfront_domain_name" {
  description = "Public URL origin (e.g. https://d123.cloudfront.net)"
  value       = try(aws_cloudfront_distribution.this[0].domain_name, "")
}

output "distribution_id" {
  value = try(aws_cloudfront_distribution.this[0].id, "")
}

output "bucket_name" {
  value = aws_s3_bucket.this.id
}

output "github_deploy_role_arn" {
  description = "IAM role ARN for GitHub Actions release uploads"
  value       = try(aws_iam_role.github_deploy[0].arn, "")
}

output "septa_poller_user" {
  value = aws_iam_user.septa_poller.name
}

output "septa_poller_access_key_id" {
  value = aws_iam_access_key.septa_poller.id
}

output "septa_poller_secret_access_key" {
  description = "Capture this now; it is shown only once at apply time."
  value       = aws_iam_access_key.septa_poller.secret
  sensitive   = true
}

output "sns_topic_arn" {
  description = "Prod SNS alerts topic ARN (empty in dev)"
  value       = try(aws_sns_topic.alerts[0].arn, "")
}