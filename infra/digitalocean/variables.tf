variable "environment" {
  description = "Environment name: dev or prod"
  type        = string

  validation {
    condition     = contains(["dev", "prod"], var.environment)
    error_message = "environment must be 'dev' or 'prod'."
  }
}

variable "region" {
  description = "DigitalOcean region"
  type        = string
  default     = "nyc3"
}

variable "droplet_size" {
  description = "DigitalOcean droplet size slug"
  type        = string
  default     = "s-1vcpu-1gb"
}

variable "droplet_image" {
  description = "DigitalOcean droplet image slug"
  type        = string
  default     = "ubuntu-24-04-x64"
}

variable "ssh_public_key" {
  description = "SSH public key for initial droplet bootstrap access"
  type        = string

  validation {
    condition     = length(trimspace(var.ssh_public_key)) > 0
    error_message = "ssh_public_key must not be empty."
  }
}

variable "deploy_public_key" {
  description = "Public SSH key for the restricted CI deploy user"
  type        = string

  validation {
    condition     = length(trimspace(var.deploy_public_key)) > 0
    error_message = "deploy_public_key must not be empty."
  }
}

variable "ssh_allowed_cidrs" {
  description = "CIDRs allowed to reach TCP/22 on the droplet"
  type        = list(string)
  default     = ["0.0.0.0/0", "::/0"]

  validation {
    condition     = length(var.ssh_allowed_cidrs) > 0
    error_message = "ssh_allowed_cidrs must contain at least one CIDR."
  }
}

variable "enable_backups" {
  description = "Enable DigitalOcean weekly backups (adds ~20% to droplet cost)"
  type        = bool
  default     = false
}

variable "enable_monitoring" {
  description = "Enable DigitalOcean droplet monitoring"
  type        = bool
  default     = true
}

variable "alert_email" {
  description = "Email address for DigitalOcean resource alerts"
  type        = string
}
