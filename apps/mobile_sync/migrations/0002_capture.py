from typing import ClassVar

from django.db import migrations

# Database capture also sees QuerySet.update(), bulk inserts, cascades, and
# writes from Celery. Only record identifiers, never serialized business data.
PROJECTIONS = {
    "customers_profile": """
        SELECT company_id, 'customers', id, assigned_agent_id FROM source
        UNION ALL SELECT o.company_id, 'orders', o.id, o.agent_id
                  FROM orders_order o JOIN source s ON o.customer_id = s.id
                  WHERE TG_OP = 'UPDATE' AND (
                      OLD.legal_name IS DISTINCT FROM NEW.legal_name
                      OR OLD.trade_name IS DISTINCT FROM NEW.trade_name
                      OR OLD.gstin IS DISTINCT FROM NEW.gstin
                      OR OLD.phone IS DISTINCT FROM NEW.phone
                      OR OLD.email IS DISTINCT FROM NEW.email
                      OR OLD.billing_address_line1 IS DISTINCT FROM NEW.billing_address_line1
                      OR OLD.shipping_address_line1 IS DISTINCT FROM NEW.shipping_address_line1
                      OR OLD.billing_address_line2 IS DISTINCT FROM NEW.billing_address_line2
                      OR OLD.shipping_address_line2 IS DISTINCT FROM NEW.shipping_address_line2
                      OR OLD.billing_city IS DISTINCT FROM NEW.billing_city
                      OR OLD.shipping_city IS DISTINCT FROM NEW.shipping_city
                      OR OLD.billing_state IS DISTINCT FROM NEW.billing_state
                      OR OLD.shipping_state IS DISTINCT FROM NEW.shipping_state
                      OR OLD.billing_pincode IS DISTINCT FROM NEW.billing_pincode
                      OR OLD.shipping_pincode IS DISTINCT FROM NEW.shipping_pincode
                  )
    """,
    "products_product": "SELECT company_id, 'products', id, category_id FROM source",
    "products_category": """
        SELECT company_id, 'categories', id, id FROM source
        UNION ALL SELECT p.company_id, 'products', p.id, p.category_id
                  FROM products_product p JOIN source s ON p.category_id = s.id
    """,
    "products_size_chart": """
        SELECT company_id, 'size_charts', id, NULL::uuid FROM source
        UNION ALL SELECT p.company_id, 'products', p.id, p.category_id
                  FROM products_product p JOIN source s ON p.size_chart_id = s.id
    """,
    "products_color_variant": """
        SELECT p.company_id, 'products', p.id, p.category_id
        FROM source s JOIN products_product p ON p.id = s.product_id
        UNION ALL SELECT o.company_id, 'orders', o.id, o.agent_id
                  FROM source s JOIN products_variant_size v ON v.color_variant_id = s.id
                  JOIN orders_item i ON i.variant_size_id = v.id JOIN orders_order o ON o.id = i.order_id
                  WHERE TG_OP = 'UPDATE' AND (
                      OLD.image IS DISTINCT FROM NEW.image OR OLD.color_name IS DISTINCT FROM NEW.color_name
                  )
    """,
    "products_variant_size": """
        SELECT p.company_id, 'products', p.id, p.category_id
        FROM source s JOIN products_color_variant v ON v.id = s.color_variant_id
        JOIN products_product p ON p.id = v.product_id
    """,
    "orders_order": """
        SELECT company_id, 'orders', id, agent_id FROM source WHERE status <> 'draft'
        UNION ALL SELECT m.company_id, 'agents', m.id, m.agent_id
                  FROM agents_company_membership m
                  JOIN source s ON m.agent_id = s.agent_id AND m.company_id = s.company_id
                  WHERE s.status <> 'draft' AND (
                      TG_OP <> 'UPDATE'
                      OR OLD.agent_id IS DISTINCT FROM NEW.agent_id
                      OR OLD.customer_id IS DISTINCT FROM NEW.customer_id
                      OR OLD.company_id IS DISTINCT FROM NEW.company_id
                      OR (OLD.status = 'draft') <> (NEW.status = 'draft')
                  )
    """,
    "agents_company_membership": "SELECT company_id, 'agents', id, agent_id FROM source",
    "accounts_user": """
        SELECT company_id, 'subadmins', id, NULL::uuid FROM source
        WHERE company_id IS NOT NULL AND role = 'subadmin'
        UNION ALL SELECT m.company_id, 'agents', m.id, m.agent_id
                  FROM source s JOIN agents_profile a ON a.user_id = s.id
                  JOIN agents_company_membership m ON m.agent_id = a.id
    """,
    "accounts_role_template_permission": """
        SELECT u.company_id, 'subadmins', u.id, NULL::uuid
        FROM source s JOIN accounts_subadmin_profile a ON a.role_template_id = s.role_template_id
        JOIN accounts_user u ON u.id = a.user_id WHERE u.company_id IS NOT NULL
    """,
    "commissions_entry": """
        SELECT m.company_id, 'agents', m.id, m.agent_id FROM source s
        JOIN agents_company_membership m ON m.agent_id = s.agent_id AND m.company_id = s.company_id
    """,
}
for table in ("orders_item", "orders_status_history", "orders_signature"):
    PROJECTIONS[table] = """
        SELECT o.company_id, 'orders', o.id, o.agent_id
        FROM source s JOIN orders_order o ON o.id = s.order_id WHERE o.status <> 'draft'
    """
for table in ("customers_document", "payments_payment", "invoices_invoice"):
    PROJECTIONS[table] = """
        SELECT c.company_id, 'customers', c.id, c.assigned_agent_id
        FROM source s JOIN customers_profile c ON c.id = s.customer_id
    """
PROJECTIONS["invoices_invoice"] += """
    UNION ALL SELECT o.company_id, 'orders', o.id, o.agent_id
              FROM source s JOIN orders_order o ON o.id = s.order_id WHERE o.status <> 'draft'
"""
PROJECTIONS["accounts_subadmin_profile"] = """
    SELECT u.company_id, 'subadmins', u.id, NULL::uuid
    FROM source s JOIN accounts_user u ON u.id = s.user_id WHERE u.company_id IS NOT NULL
"""
for table in (
    "accounts_subadmin_permission",
    "accounts_subadmin_profile_restricted_agents",
    "accounts_subadmin_profile_restricted_categories",
):
    field = (
        "sub_admin_id"
        if table == "accounts_subadmin_permission"
        else "subadminprofile_id"
    )
    PROJECTIONS[table] = f"""
        SELECT u.company_id, 'subadmins', u.id, NULL::uuid
        FROM source s JOIN accounts_subadmin_profile a ON a.id = s.{field}
        JOIN accounts_user u ON u.id = a.user_id WHERE u.company_id IS NOT NULL
    """


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for index, (table, projection) in enumerate(PROJECTIONS.items()):
        function = f"lable_mobile_capture_{index}"
        schema_editor.execute(f"""
            CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                WITH source AS (
                    SELECT * FROM jsonb_populate_recordset(NULL::{table},
                        CASE TG_OP
                            WHEN 'INSERT' THEN jsonb_build_array(to_jsonb(NEW))
                            WHEN 'DELETE' THEN jsonb_build_array(to_jsonb(OLD))
                            ELSE jsonb_build_array(to_jsonb(OLD), to_jsonb(NEW))
                        END
                    )
                ), affected AS ({projection})
                INSERT INTO mobile_sync_syncchange
                    (company_id, resource, object_id, visibility, created_at)
                SELECT DISTINCT affected.*, CURRENT_TIMESTAMP FROM affected;
                RETURN NULL;
            END;
            $$;
            CREATE TRIGGER lable_mobile_capture AFTER INSERT OR UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION {function}();
        """)


def uninstall(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for index, table in enumerate(PROJECTIONS):
        schema_editor.execute(f"DROP TRIGGER IF EXISTS lable_mobile_capture ON {table}")
        schema_editor.execute(f"DROP FUNCTION IF EXISTS lable_mobile_capture_{index}()")


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("mobile_sync", "0001_initial"),
        ("products", "0013_merge_product_history"),
        ("orders", "0009_order_offline_ref_order_unique_offline_order_ref"),
        ("customers", "0004_remove_customerprofile_internal_notes_and_more"),
        ("agents", "0007_remove_custom_commission_plan"),
        ("accounts", "0006_alter_permission_module_and_more"),
        ("payments", "0003_remove_payment_is_from_tally_and_more"),
        ("invoices", "0007_alter_invoice_invoice_number_and_more"),
        ("commissions", "0006_convert_old_statuses_to_not_paid"),
    ]
    operations: ClassVar = [migrations.RunPython(install, uninstall)]
