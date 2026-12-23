resource "digitalocean_monitor_alert" "disk" {
  description = "Deviated SEPTA droplet disk utilization above 80%"
  type        = "v1/insights/droplet/disk_utilization_percent"
  compare     = "GreaterThan"
  value       = 80
  window      = "10m"
  entities = [
    digitalocean_droplet.poller.id,
  ]
  alerts {
    email = [var.alert_email]
  }
}

resource "digitalocean_monitor_alert" "memory" {
  description = "Deviated SEPTA droplet memory utilization above 90%"
  type        = "v1/insights/droplet/memory_utilization_percent"
  compare     = "GreaterThan"
  value       = 90
  window      = "10m"
  entities = [
    digitalocean_droplet.poller.id,
  ]
  alerts {
    email = [var.alert_email]
  }
}
