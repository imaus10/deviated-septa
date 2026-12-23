locals {
  name = "septa-poller-${var.environment}"
  tags = ["deviated-septa", var.environment]

  cloud_init = templatefile("${path.module}/cloud-init.yaml.tftpl", {
    bootstrap_sh_b64         = base64encode(file("${path.module}/bootstrap.sh"))
    septa_deploy_b64         = base64encode(file("${path.module}/bin/septa-deploy"))
    septa_deploy_wrapper_b64 = base64encode(file("${path.module}/bin/septa-deploy-wrapper"))
    septa_configure_env_b64  = base64encode(file("${path.module}/bin/septa-configure-env"))
    septa_activate_b64       = base64encode(file("${path.module}/bin/septa-activate"))
    sudoers_b64              = base64encode(file("${path.module}/sudoers/septa-deploy"))
    ssh_hardening_b64        = base64encode(file("${path.module}/ssh/99-septa-hardening.conf"))
    logrotate_septa_b64      = base64encode(file("${path.module}/logrotate/septa"))
    poller_service_b64       = base64encode(file("${path.module}/systemd/septa-poller.service"))
    poller_timer_b64         = base64encode(file("${path.module}/systemd/septa-poller.timer"))
    archiver_service_b64     = base64encode(file("${path.module}/systemd/septa-archiver.service"))
    archiver_timer_b64       = base64encode(file("${path.module}/systemd/septa-archiver.timer"))
    septa_notify_service_b64 = base64encode(file("${path.module}/systemd/septa-notify@.service"))
    deploy_public_key_b64    = base64encode(format("%s\n", trimspace(var.deploy_public_key)))
  })
}

resource "digitalocean_ssh_key" "bootstrap" {
  name       = "${local.name}-bootstrap"
  public_key = var.ssh_public_key
}

resource "digitalocean_droplet" "poller" {
  name       = local.name
  region     = var.region
  size       = var.droplet_size
  image      = var.droplet_image
  ssh_keys   = [digitalocean_ssh_key.bootstrap.fingerprint]
  backups    = var.enable_backups
  monitoring = var.enable_monitoring
  ipv6       = false
  user_data  = local.cloud_init
  tags       = local.tags

  lifecycle {
    ignore_changes = [user_data]
  }
}

resource "digitalocean_firewall" "poller" {
  name        = "${local.name}-fw"
  droplet_ids = [digitalocean_droplet.poller.id]

  inbound_rule {
    protocol         = "tcp"
    port_range       = "22"
    source_addresses = var.ssh_allowed_cidrs
  }

  outbound_rule {
    protocol              = "tcp"
    port_range            = "80"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }

  outbound_rule {
    protocol              = "tcp"
    port_range            = "443"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }

  outbound_rule {
    protocol              = "udp"
    port_range            = "53"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }

  outbound_rule {
    protocol              = "udp"
    port_range            = "123"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }
}
