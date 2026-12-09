variable "test_uptime_targets" {
  description = "Public test endpoints monitored by DigitalOcean Uptime."
  type        = set(string)
  default     = []
  validation {
    condition     = length(setsubtract(var.test_uptime_targets, ["login", "api"])) == 0
    error_message = "Choose login, api or both."
  }
}

resource "digitalocean_uptime_check" "test" {
  for_each = var.test_uptime_targets
  name     = "Centrail test ${each.key}"
  target   = "https://test.centrail.online/${each.key == "login" ? "login" : "api/backend/ready"}"
  type     = "https"
  regions  = ["eu_west"]
  enabled  = true
}

resource "digitalocean_uptime_alert" "test" {
  for_each = digitalocean_uptime_check.test
  check_id = each.value.id
  name     = "Centrail test ${each.key} unavailable"
  type     = "down"
  period   = "5m"
  notifications {
    email = ["kkibui@centrail.online"]
  }
}
