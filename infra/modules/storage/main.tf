variable "name" { type = string }
variable "region" { type = string }
variable "project" { type = string }
variable "origins" { type = list(string) }

data "digitalocean_project" "existing" { name = var.project }

resource "digitalocean_spaces_bucket" "statements" {
  name   = var.name
  region = var.region
  acl    = "private"
  dynamic "cors_rule" {
    for_each = length(var.origins) > 0 ? [1] : []
    content {
      allowed_origins = var.origins
      allowed_methods = ["GET", "PUT"]
      allowed_headers = ["Content-Type"]
    }
  }
  versioning { enabled = true }
  lifecycle { prevent_destroy = true }
}
resource "digitalocean_project_resources" "storage" {
  project   = data.digitalocean_project.existing.id
  resources = [digitalocean_spaces_bucket.statements.urn]
}
resource "digitalocean_spaces_key" "app" {
  name = "${var.name}-runtime"
  grant {
    bucket     = digitalocean_spaces_bucket.statements.name
    permission = "readwrite"
  }
}
output "access_key" {
  value     = digitalocean_spaces_key.app.access_key
  sensitive = true
}
output "secret_key" {
  value     = digitalocean_spaces_key.app.secret_key
  sensitive = true
}
