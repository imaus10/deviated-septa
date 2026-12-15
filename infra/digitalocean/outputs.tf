output "droplet_id" {
  description = "DigitalOcean droplet ID"
  value       = digitalocean_droplet.poller.id
}

output "droplet_name" {
  description = "DigitalOcean droplet name"
  value       = digitalocean_droplet.poller.name
}

output "ipv4_address" {
  description = "Droplet public IPv4 address"
  value       = digitalocean_droplet.poller.ipv4_address
}

output "bootstrap_ssh_command" {
  description = "SSH command for initial root bootstrap"
  value       = "ssh root@${digitalocean_droplet.poller.ipv4_address}"
}

output "deploy_ssh_command" {
  description = "SSH command for the restricted deploy user"
  value       = "ssh deploy@${digitalocean_droplet.poller.ipv4_address}"
}

output "firewall_id" {
  description = "DigitalOcean firewall ID"
  value       = digitalocean_firewall.poller.id
}

output "ssh_key_fingerprint" {
  description = "Registered bootstrap SSH key fingerprint"
  value       = digitalocean_ssh_key.bootstrap.fingerprint
}
