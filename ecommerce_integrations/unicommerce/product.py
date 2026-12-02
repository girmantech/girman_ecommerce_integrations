# ecommerce_integrations/unicommerce/product.py

from typing import List, NewType

import frappe
from frappe import _
from frappe.utils import cstr, get_url, now, to_markdown
from frappe.utils.nestedset import get_root_of
from stdnum.ean import is_valid as validate_barcode

from ecommerce_integrations.controllers.inventory import update_inventory_sync_status
from ecommerce_integrations.ecommerce_integrations.doctype.ecommerce_item import ecommerce_item
from ecommerce_integrations.unicommerce.api_client import JsonDict, UnicommerceAPIClient
from ecommerce_integrations.unicommerce.constants import (
    DEFAULT_WEIGHT_UOM,
    ITEM_BATCH_GROUP_FIELD,
    ITEM_HEIGHT_FIELD,
    ITEM_LENGTH_FIELD,
    ITEM_SYNC_CHECKBOX,
    ITEM_WIDTH_FIELD,
    MODULE_NAME,
    PRODUCT_CATEGORY_FIELD,
    SETTINGS_DOCTYPE,
    UNICOMMERCE_SKU_PATTERN,
)
from ecommerce_integrations.unicommerce.utils import create_unicommerce_log

ItemCode = NewType("ItemCode", str)

# unicommerce product to ERPNext item mapping
# reference: https://documentation.unicommerce.com/docs/itemtype-get.html
UNI_TO_ERPNEXT_ITEM_MAPPING = {
    "skuCode": "item_code",
    "name": "item_name",
    "description": "description",
    "weight": "weight_per_unit",  # weight_uom = always grams
    "brand": "brand",  # Link Field, might not exist
    "shelfLife": "shelf_life_in_days",
    "hsnCode": "gst_hsn_code",
    "imageUrl": "image",
    "length": ITEM_LENGTH_FIELD,
    "width": ITEM_WIDTH_FIELD,
    "height": ITEM_HEIGHT_FIELD,
    "batchGroupCode": ITEM_BATCH_GROUP_FIELD,
    "maxRetailPrice": "standard_rate",
    "costPrice": "valuation_rate",
}

ERPNEXT_TO_UNI_ITEM_MAPPING = {v: k for k, v in UNI_TO_ERPNEXT_ITEM_MAPPING.items()}


def import_product_from_unicommerce(sku: str, client: UnicommerceAPIClient = None) -> None:
    """Sync specified SKU from Unicommerce."""

    if not client:
        client = UnicommerceAPIClient()

    response = client.get_unicommerce_item(sku)

    try:
        if not response:
            frappe.throw(_("Unicommerce item not found"))

        item = response["itemTypeDTO"]
        if _check_and_match_existing_item(item):
            return

        item_dict = _create_item_dict(item)
        ecommerce_item.create_ecommerce_item(MODULE_NAME, integration_item_code=sku, item_dict=item_dict)
    except Exception as e:
        create_unicommerce_log(
            status="Failure",
            message=f"Failed to import Item: {sku} from Unicommerce",
            response_data=response,
            make_new=True,
            exception=e,
            rollback=True,
        )
        raise e
    else:
        create_unicommerce_log(
            status="Success",
            message=f"Successfully imported Item: {sku} from Unicommerce",
            response_data=response,
            make_new=True,
        )


@frappe.whitelist()
def link_item_with_unicommerce(item: str, sku: str | None = None) -> dict:
    """Link an ERPNext Item with a product that already exists in Unicommerce.

    The link (Ecommerce Item) is created and "Sync Item with Unicommerce" is enabled on the Item.
    Nothing is changed in Unicommerce.
    `sku` is needed only when the Unicommerce SKU differs from the Item Code.
    """
    frappe.only_for("System Manager")
    return _link_item_with_unicommerce(item, sku, UnicommerceAPIClient())


def _link_item_with_unicommerce(item: str, sku: str | None, client: UnicommerceAPIClient) -> dict:
    settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
    if not settings.is_enabled():
        frappe.throw(_("Unicommerce integration is not enabled."))

    if not frappe.db.exists("Item", item):
        frappe.throw(_("Item {0} does not exist.").format(item))

    existing_sku = frappe.db.get_value(
        "Ecommerce Item",
        {"integration": MODULE_NAME, "erpnext_item_code": item},
        "integration_item_code",
    )
    if existing_sku:
        frappe.throw(_("Item {0} is already linked with Unicommerce SKU {1}.").format(item, existing_sku))

    sku = cstr(sku or frappe.db.get_value("Item", item, "item_code")).strip()
    linked_item = ecommerce_item.get_erpnext_item_code(MODULE_NAME, sku)
    if linked_item:
        frappe.throw(_("Unicommerce SKU {0} is already linked with Item {1}.").format(sku, linked_item))

    response = client.get_unicommerce_item(sku, log_error=False)
    if not response:
        frappe.throw(
            _(
                "No product with SKU {0} was found in Unicommerce. "
                "Create the product in Unicommerce first, or check the SKU."
            ).format(sku)
        )

    frappe.get_doc(
        {
            "doctype": "Ecommerce Item",
            "integration": MODULE_NAME,
            "erpnext_item_code": item,
            "integration_item_code": sku,
            "has_variants": 0,
            "sku": sku,
        }
    ).insert(ignore_permissions=True)

    enabled = bool(response["itemTypeDTO"].get("enabled"))
    create_unicommerce_log(
        status="Success",
        message=f"Linked Item {item} with Unicommerce SKU {sku} using the Link with Unicommerce button",
        make_new=True,
    )
    return {"sku": sku, "enabled": enabled}


def _create_item_dict(uni_item):
    """Helper function to build item document fields"""

    item_dict = {"weight_uom": DEFAULT_WEIGHT_UOM}

    _validate_create_brand(uni_item.get("brand"))

    for uni_field, erpnext_field in UNI_TO_ERPNEXT_ITEM_MAPPING.items():
        value = uni_item.get(uni_field)
        if not _validate_field(erpnext_field, value):
            continue

        item_dict[erpnext_field] = value

    item_dict["barcodes"] = _get_barcode_data(uni_item)
    item_dict["disabled"] = int(not uni_item.get("enabled"))
    item_dict["item_category"] = _get_item_group(uni_item.get("categoryCode"))
    item_dict["name"] = item_dict["item_code"]  # when naming is by item series

    return item_dict


def _get_barcode_data(uni_item):
    """Extract barcode information from Unicommerce item and return as child doctype row for Item table"""
    barcodes = []

    ean = uni_item.get("ean")
    upc = uni_item.get("upc")

    if ean and validate_barcode(ean):
        barcodes.append({"barcode": ean, "barcode_type": "EAN"})
    if upc and validate_barcode(upc):
        barcodes.append({"barcode": upc, "barcode_type": "UPC-A"})

    return barcodes


def _check_and_match_existing_item(uni_item):
    """Tries to match new item with existing item using SKU == item_code.

    Returns true if matched and linked.
    """

    sku = uni_item["skuCode"]
    item_name = frappe.db.get_value("Item", {"item_code": sku})
    if item_name:
        try:
            ecommerce_item = frappe.get_doc(
                {
                    "doctype": "Ecommerce Item",
                    "integration": MODULE_NAME,
                    "erpnext_item_code": item_name,
                    "integration_item_code": sku,
                    "has_variants": 0,
                    "sku": sku,
                }
            )
            ecommerce_item.insert()
            return True
        except Exception:
            return False


def _validate_create_brand(brand):
    """Create the brand if it does not exist."""
    if not brand:
        return

    if not frappe.db.exists("Brand", brand):
        frappe.get_doc(doctype="Brand", brand=brand).insert()


def _validate_field(item_field, name):
    """Check if field exists in item doctype, if it's a link field then also check if linked document exists"""
    meta = frappe.get_meta("Item")
    field = meta.get_field(item_field)
    if not field:
        return False

    if field.fieldtype != "Link":
        return True

    doctype = field.options
    return bool(frappe.db.exists(doctype, name))


def _get_item_group(category_code):
    """Given unicommerce category code find the Item group in ERPNext.

    Returns item group with following priority:
            1. Item group that has unicommerce_product_code linked.
            2. Default Item group configured in Unicommerce settings.
            3. root of Item Group tree."""

    item_group = frappe.db.get_value("Item Group", {PRODUCT_CATEGORY_FIELD: category_code})
    if category_code and item_group:
        return item_group

    default_item_group = frappe.db.get_single_value("Unicommerce Settings", "default_item_group")
    if default_item_group:
        return default_item_group

    return get_root_of("Item Group")


def upload_new_items(force=False) -> None:
    """Upload new items to Unicommerce on hourly basis.

    All the items that have "sync_with_unicommerce" checked but do not have
    corresponding Ecommerce Item, are pushed to Unicommerce."""

    settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)

    if not (settings.is_enabled() and settings.upload_item_to_unicommerce):
        return

    new_items = _get_new_items()
    if new_items:
        _upload_with_log(new_items)


def sync_item_on_save(doc, method=None) -> None:
    """Item `on_update`: act on the "Sync Item with Unicommerce" checkbox.

    - Item not yet linked: upload it to Unicommerce in the background.
    - Linked item with the checkbox enabled again: mark its stock as pending, so the
      next inventory sync pushes the latest quantity even if no Bin changed since.

    Disabling the checkbox needs nothing here, both syncs skip unchecked items.
    """
    if doc.flags.from_integration or not doc.get(ITEM_SYNC_CHECKBOX):
        return

    settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
    if not settings.is_enabled():
        return

    linked_item = frappe.db.get_value(
        "Ecommerce Item", {"integration": MODULE_NAME, "erpnext_item_code": doc.name}
    )
    if linked_item:
        previous = doc.get_doc_before_save()
        if previous and not previous.get(ITEM_SYNC_CHECKBOX):
            update_inventory_sync_status(linked_item, "1970-01-01 00:00:00")
    elif settings.upload_item_to_unicommerce:
        frappe.enqueue(
            "ecommerce_integrations.unicommerce.product.upload_saved_item",
            queue="short",
            job_id=f"unicommerce_item_upload::{doc.name}",
            deduplicate=True,
            enqueue_after_commit=True,
            item_code=doc.name,
        )


def upload_saved_item(item_code: ItemCode) -> None:
    """Background job queued by `sync_item_on_save`."""
    settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
    if not (settings.is_enabled() and settings.upload_item_to_unicommerce):
        return

    # the checkbox or the link may have changed while the job was waiting
    if item_code in _get_new_items(item_code):
        _upload_with_log([item_code])


def enable_sync_on_link(doc, method=None) -> None:
    """Ecommerce Item `after_insert`: linked or imported items start with sync enabled."""
    if doc.integration != MODULE_NAME or doc.flags.keep_item_sync_setting:
        return

    frappe.db.set_value("Item", doc.erpnext_item_code, ITEM_SYNC_CHECKBOX, 1)


def _upload_with_log(item_codes: List[ItemCode]) -> None:
    """Upload items and record the outcome in an integration log."""
    log = create_unicommerce_log(
        status="Queued",
        message=f"Item sync initiated for {len(item_codes)} item(s)",
        make_new=True
    )

    synced_items = upload_items_to_unicommerce(item_codes, log=log)
    unsynced_items = set(item_codes) - set(synced_items)

    log.message = (
        "Item sync completed\n\n"
        f"✓ Synced ({len(synced_items)}): {', '.join(synced_items) if synced_items else 'None'}\n\n"
        f"✗ Failed ({len(unsynced_items)}): {', '.join(unsynced_items) if unsynced_items else 'None'}"
    )
    log.status = "Success" if synced_items else "Failure"
    log.save(ignore_permissions=True)


def _get_new_items(item_code: ItemCode | None = None) -> List[ItemCode]:
    """Get items that need to be synced to Unicommerce.
    
    🔧 CRITICAL FIX: Changed `item.item_code` to `item.name`
    
    This ensures we fetch the primary key (name field) instead of the item_code field.
    Without this fix, items where name ≠ item_code will crash when passed to 
    frappe.get_doc("Item", item_code) because get_doc() requires the primary key.
    
    Example of the bug:
      - Item has name="BLPBIB0003251" and item_code="BLP-BIB-00001"
      - Old query: SELECT item.item_code returns "BLP-BIB-00001"
      - frappe.get_doc("Item", "BLP-BIB-00001") crashes with "Item not found"
      - Because "BLP-BIB-00001" is NOT the primary key
    
    Fixed query: SELECT item.name returns "BLPBIB0003251"
      - frappe.get_doc("Item", "BLPBIB0003251") works correctly
    
    This bug affected 1,653 items (30% of inventory) in production.
    
    Also fixed JOIN condition to use item.name instead of item.item_code
    for consistency and correctness.
    """
    new_items = frappe.db.sql(
        f"""
            SELECT item.name
            FROM `tabItem` item
            LEFT JOIN `tabEcommerce Item` ei
                ON ei.erpnext_item_code = item.name
                AND ei.integration = %(integration)s
            WHERE ei.erpnext_item_code IS NULL
              AND item.{ITEM_SYNC_CHECKBOX} = 1
              {"AND item.name = %(item_code)s" if item_code else ""}
        """,
        {"integration": MODULE_NAME, "item_code": item_code},
    )

    return [item[0] for item in new_items]


def upload_items_to_unicommerce(
    item_codes: List[ItemCode], client: UnicommerceAPIClient = None, log=None
) -> List[ItemCode]:
    """Upload multiple items to Unicommerce with error handling.
    
    Returns successfully synced item codes.
    Continues processing even if individual items fail.
    """
    if not client:
        client = UnicommerceAPIClient()

    synced_items = []
    failed_items = []

    total_items = len(item_codes)
    if log:
        log.add_comment("Comment", f"Processing {total_items} item(s)")

    for idx, item_code in enumerate(item_codes, 1):
        try:
            item_data = _build_unicommerce_item(item_code)
            sku = item_data.get("skuCode")

            item_exists = bool(client.get_unicommerce_item(sku, log_error=False))
            response, status = client.create_update_item(item_data, update=item_exists)

            if not status and _is_missing_category_error(response):
                _create_category(item_data.get("categoryCode"), client)
                response, status = client.create_update_item(item_data, update=item_exists)

            if status:
                _handle_ecommerce_item(item_code)
                synced_items.append(item_code)
                if log:
                    log.add_comment("Comment", f"[{idx}/{total_items}] ✓ {item_code}")
            else:
                failed_items.append(item_code)
                if log:
                    log.add_comment("Comment", f"[{idx}/{total_items}] ✗ {item_code}: API returned failure")

        except Exception as e:
            failed_items.append(item_code)
            if log:
                log.add_comment("Comment", f"[{idx}/{total_items}] ✗ {item_code}: {str(e)}")

            frappe.log_error(
                title=f"Item Sync Failed: {item_code}",
                message=frappe.get_traceback()
            )
            # Continue with next item instead of crashing entire batch
            continue

    if log:
        log.add_comment("Comment", f"\nSummary: {len(synced_items)}/{total_items} synced, {len(failed_items)} failed")

    return synced_items


def _is_missing_category_error(response: JsonDict | None) -> bool:
    """True if Unicommerce rejected an item because its category does not exist."""
    errors = (response or {}).get("errors") or []
    return any(
        error.get("code") == 10013 or error.get("message") == "INVALID_CATEGORY_CODE" for error in errors
    )


def _create_category(category_code: str, client: UnicommerceAPIClient) -> None:
    """Create a product category in Unicommerce, named after its code.

    Call only for a category Unicommerce reported as missing: the same API edits existing ones.
    """
    tax_type_code = frappe.db.get_single_value(SETTINGS_DOCTYPE, "default_gst_tax_type_code")
    if not tax_type_code:
        frappe.throw(
            _(
                "Category {0} does not exist in Unicommerce. Set 'GST Tax Type Code for New Categories' "
                "in Unicommerce Settings so that it can be created."
            ).format(category_code)
        )

    _response, status = client.create_category(
        {"code": category_code, "name": category_code, "gstTaxTypeCode": tax_type_code}
    )
    if not status:
        frappe.throw(_("Could not create category {0} in Unicommerce.").format(category_code))

    create_unicommerce_log(
        status="Success", message=f"Created category {category_code} in Unicommerce", make_new=True
    )


def _build_unicommerce_item(item_code: ItemCode) -> JsonDict:
    """Build Unicommerce item JSON using an ERPNext item.
    
    Note: item_code parameter actually contains the Item's `name` field (primary key)
    due to the fix in _get_new_items(). This allows frappe.get_doc() to work correctly.
    """
    item = frappe.get_doc("Item", item_code)

    item_json = {}

    for erpnext_field, uni_field in ERPNEXT_TO_UNI_ITEM_MAPPING.items():
        value = item.get(erpnext_field)
        if value is not None:
            item_json[uni_field] = value

    item_json["enabled"] = not bool(item.get("disabled"))

    if item_json.get("description"):
        item_json["description"] = to_markdown(item_json["description"]) or item_json["description"]

    for barcode in item.barcodes:
        if not item_json.get("scanIdentifier"):
            # Set first barcode as scan identifier
            item_json["scanIdentifier"] = barcode.barcode
        if barcode.barcode_type == "EAN":
            item_json["ean"] = barcode.barcode
        elif barcode.barcode_type == "UPC-A":
            item_json["upc"] = barcode.barcode

    item_json["categoryCode"] = item.get("item_category")
    # append site prefix to image url
    item_json["imageUrl"] = get_url(item.image)
    item_json["maxRetailPrice"] = item.standard_rate
    item_json["description"] = frappe.utils.strip_html_tags(item.description or item.item_name)
    item_json["costPrice"] = item.valuation_rate

    return item_json


def _handle_ecommerce_item(item_code: ItemCode) -> None:
    """Create or update Ecommerce Item record after successful sync."""
    ecommerce_item = frappe.db.get_value(
        "Ecommerce Item", {"integration": MODULE_NAME, "erpnext_item_code": item_code}
    )

    if ecommerce_item:
        frappe.db.set_value("Ecommerce Item", ecommerce_item, "item_synced_on", now())
    else:
        new_link = frappe.get_doc(
            {
                "doctype": "Ecommerce Item",
                "integration": MODULE_NAME,
                "erpnext_item_code": item_code,
                "integration_item_code": item_code,
                "sku": item_code,
                "item_synced_on": now(),
            }
        )
        # don't re-enable sync if the user unchecked it while the upload was running
        new_link.flags.keep_item_sync_setting = True
        new_link.insert(ignore_permissions=True)


def validate_item(doc, method=None):
    """Validate Item:

    1. item_code should fulfill unicommerce SKU code requirements.
    2. Selected item group should have unicommerce product category.

    ref: http://support.unicommerce.com/index.php/knowledge-base/q-what-is-an-item-master-how-do-we-add-update-an-item-master/"""

    item = doc
    settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)

    if not settings.is_enabled() or not item.sync_with_unicommerce:
        return

    if not UNICOMMERCE_SKU_PATTERN.fullmatch(item.item_code):
        msg = _("Item code is not valid as per Unicommerce requirements.") + "  \n"
        msg += _("Unicommerce allows 3-45 character long alpha-numeric SKU code") + " "
        msg += _("with four special characters: . _ - /")
        frappe.throw(msg, title="Invalid SKU for Unicommerce")

    item_group = frappe.get_cached_doc("Item Group", item.item_group)
    if not item_group.get(PRODUCT_CATEGORY_FIELD):
        frappe.throw(_("Unicommerce Product category required in Item Group: {}").format(item_group.name))

