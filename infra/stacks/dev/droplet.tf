variable "test_ssh_public_key" {
  type        = string
  description = "Public OpenSSH key for the test deployment account."
  validation {
    condition     = can(regex("^(ssh-ed25519|ssh-rsa|ecdsa-sha2-[^ ]+) [A-Za-z0-9+/=]+", trimspace(var.test_ssh_public_key)))
    error_message = "Supply an OpenSSH public key."
  }
}

variable "test_ssh_key_id" {
  type        = string
  default     = null
  description = "Existing matching DigitalOcean SSH key ID or fingerprint. Omit to register the public key."
}

variable "test_ssh_source_cidrs" {
  type        = list(string)
  description = "Trusted source networks that may connect over SSH."
  validation {
    condition     = length(var.test_ssh_source_cidrs) > 0 && alltrue([for network in var.test_ssh_source_cidrs : can(cidrhost(network, 0))])
    error_message = "Supply at least one valid SSH source CIDR."
  }
}

variable "test_droplet_size" {
  type    = string
  default = "s-1vcpu-2gb"
}

resource "digitalocean_ssh_key" "test" {
  count      = var.test_ssh_key_id == null ? 1 : 0
  name       = "${var.project}-deploy"
  public_key = trimspace(var.test_ssh_public_key)
}

resource "digitalocean_droplet" "test" {
  name     = "${var.project}-api"
  region   = var.region
  size     = var.test_droplet_size
  image    = "ubuntu-24-04-x64"
  ssh_keys = [var.test_ssh_key_id != null ? var.test_ssh_key_id : digitalocean_ssh_key.test[0].id]
  user_data = join("\n", ["#cloud-config", yamlencode({
    ssh_pwauth     = false
    package_update = true
    packages       = ["docker.io", "docker-compose-v2"]
    users = ["default", {
      name                = "deploy"
      shell               = "/bin/bash"
      lock_passwd         = true
      ssh_authorized_keys = [trimspace(var.test_ssh_public_key)]
    }]
    runcmd = [
      ["systemctl", "enable", "--now", "docker"],
      ["usermod", "-aG", "docker", "deploy"],
      ["install", "-d", "-m", "0700", "-o", "deploy", "-g", "deploy", "/etc/centrail"]
    ]
  })])
}

resource "digitalocean_firewall" "test" {
  name        = "${var.project}-api"
  droplet_ids = [digitalocean_droplet.test.id]
  inbound_rule {
    protocol         = "tcp"
    port_range       = "22"
    source_addresses = var.test_ssh_source_cidrs
  }
  dynamic "inbound_rule" {
    for_each = toset(["80", "443"])
    content {
      protocol         = "tcp"
      port_range       = inbound_rule.value
      source_addresses = ["0.0.0.0/0"]
    }
  }
  dynamic "outbound_rule" {
    for_each = toset(["tcp", "udp", "icmp"])
    content {
      protocol              = outbound_rule.value
      port_range            = outbound_rule.value == "icmp" ? null : "1-65535"
      destination_addresses = ["0.0.0.0/0", "::/0"]
    }
  }
}

data "digitalocean_project" "test" {
  name = var.project
}

resource "digitalocean_project_resources" "test_host" {
  project   = data.digitalocean_project.test.id
  resources = [digitalocean_droplet.test.urn]
}

output "test_ssh_target" {
  value = "deploy@${digitalocean_droplet.test.ipv4_address}"
}
