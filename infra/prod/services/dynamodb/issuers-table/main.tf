module "table" {
  source = "../../../../modules/dynamodb/table"

  name     = "${var.project_name}-${var.environment}-issuers"
  hash_key = "symbol"

  attributes = [
    { name = "symbol", type = "S" },
  ]

  tags = var.tags
}
