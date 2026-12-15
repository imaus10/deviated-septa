variable "environment" {
  description = "Environment name: dev or prod"
  type        = string

  validation {
    condition     = contains(["dev", "prod"], var.environment)
    error_message = "environment must be 'dev' or 'prod'."
  }
}

variable "use_cloudfront" {
  description = "Serve public/ through CloudFront (true) or directly from S3 (false). "
  type        = bool
  default     = false
}

variable "region" {
  description = "AWS region"
  type        = string
  default     = "us-east-1"
}

variable "github_repository" {
  description = "GitHub repository allowed to deploy releases (owner/name)"
  type        = string
  default     = "imaus10/deviated-septa"

  validation {
    condition     = can(regex("^[^/]+/[^/]+$", var.github_repository))
    error_message = "github_repository must be in owner/name form."
  }
}

variable "alert_email" {
  description = "Email address for AWS billing budget alerts"
  type        = string
}

variable "budget_limit" {
  description = "Monthly cost budget ceiling (USD)"
  type        = number
  default     = 20
}