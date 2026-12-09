variable "project" { type = string }
variable "bucket" { type = string }
variable "region" { type = string }
variable "origins" {
  type    = list(string)
  default = []
}
module "storage" {
  source  = "../../modules/storage"
  project = var.project
  name    = var.bucket
  region  = var.region
  origins = var.origins
}
output "storage_access_key" {
  value     = module.storage.access_key
  sensitive = true
}
output "storage_secret_key" {
  value     = module.storage.secret_key
  sensitive = true
}
