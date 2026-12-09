variable "state_bucket" { type = string }
variable "region" { type = string }
resource "digitalocean_spaces_bucket" "state" {
  name   = var.state_bucket
  region = var.region
  acl    = "private"
  versioning { enabled = true }
  lifecycle { prevent_destroy = true }
}
