from io import BytesIO
import pandas as pd
from fastapi import HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from app.models import (
    User,
    ProductMaster,
    CPLList,
    ModificationAction,
)
from app.schemas.pricelist import CPLUploadResponse
from app.services.jobs import create_job
from app.utils import s3_upload as s3
from app.utils.pricelist import (
    normalize_headers,
    find_header_row,
    product_identity,
    parse_price,
    clean,
    normalize_upper,
    safe_compare,
)


def upload_cpl_service(
    db: Session,
    client_id: int,
    files: list,
    user_email: str,
    progress_callback=None,
    job_id: int = None,
) -> CPLUploadResponse:

    def notify(message: str, percent: int, **kwargs):
        if progress_callback:
            progress_callback(message=message, percent=percent, **kwargs)

    notify("Reading files...", 10)
    user = db.query(User).filter_by(email=user_email).first()
    if not user:
        raise HTTPException(status_code=401, detail="Invalid user")

    if not job_id:
        job = create_job(db, client_id, user_email)
        job_id = job.job_id

    # Save the raw uploaded files to S3 up front, before any parsing/
    # analysis runs, instead of only after everything below succeeds. If a
    # file turns out to be malformed (bad headers, the pandas reindex bug,
    # etc.) and this function raises partway through, the original upload
    # is still on S3 and recorded against this job_id - so it can be
    # inspected or reprocessed instead of being lost with the exception.
    notify("Saving uploaded files...", 15)
    for file in files:
        file.file.seek(0)
        s3.save_uploaded_file(db, client_id, file, user_email, "cpl_upload", job_id)

    required_cols = {
        "part_number",
        "commercial_list_price_(gv)",
    }

    # The only columns this function ever reads (via row.get(...) below).
    # Client CPL templates routinely carry extra clutter on the same row as
    # the real headers - color-coded legends ("Leave as is", "Add to
    # Catalog", ...), blank gap columns, dealer-cost columns, etc. Blank
    # header cells all normalize to the same "nan" string, so keeping that
    # clutter around leaves the DataFrame with duplicate column names; when
    # multiple files are combined below, pd.concat has to reindex columns
    # across them and raises "Reindexing only valid with uniquely valued
    # Index objects". Selecting down to just the known columns avoids that
    # and drops data we'd never use anyway.
    known_cols = required_cols | {
        "manufacturer",
        "product_description",
        "product_name",
        "country_of_origin_(coo)",
    }

    dataframes = []

    for file in files:
        raw_df = pd.read_excel(BytesIO(file.file.read()), header=None)
        
        header_row = find_header_row(raw_df)
        if header_row == -1:
             raise HTTPException(
                status_code=400,
                detail=f"Could not detect header row in file: {file.filename}"
             )

        header_vals = raw_df.iloc[header_row]
        # Drop columns with no header label (blank/NaN cells trailing the real
        # header row) - keeping them turns into duplicate "nan" column labels
        # once headers are normalized, which breaks pd.concat/reindex later.
        valid_mask = header_vals.notna() & (header_vals.astype(str).str.strip() != "")
        raw_df = raw_df.loc[:, valid_mask]
        header_vals = header_vals[valid_mask]

        df = raw_df.iloc[header_row + 1:].copy()
        df.columns = header_vals
        df.reset_index(drop=True, inplace=True)

        df = normalize_headers(df)

        missing = required_cols - set(df.columns)

        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"File {file.filename} is missing required columns: {', '.join(missing)}"
            )

        # Take only the columns this function actually reads. Client
        # templates carry extra columns alongside the real headers (dealer
        # cost, color-coded legends like "Leave as is" / "Add to Catalog",
        # etc.) that we never use - dropping them here, rather than
        # carrying them through pd.concat below, keeps each file's frame
        # limited to a known, uniquely-named set of columns.
        df = df.loc[:, [c for c in known_cols if c in df.columns]]

        dataframes.append(df)

    if not dataframes:
         raise HTTPException(status_code=400, detail="No readable data found in the uploaded files")

    # Combine all valid dataframes
    df = pd.concat(dataframes, ignore_index=True)
    total_rows = len(df)

    cpl_map = {}

    notify("Fetching product master...", 30)
    products = (
            db.query(ProductMaster)
            .filter_by(client_id=client_id, is_deleted=False)
            .all()
        )

    product_map = {}
    part_number_map = {}

    for p in products:
        key = product_identity(
            p.manufacturer,
            p.manufacturer_part_number,
        )
        if key:
            product_map[key] = p
        
        # Part number map for fallback
        pn_key = normalize_upper(p.manufacturer_part_number)
        if pn_key:
            part_number_map[pn_key] = p

    # Rows are flushed to the DB in bounded batches so memory stays flat
    # regardless of file size, instead of holding every row (and every
    # bulk-insert dict) in memory at once for the whole file.
    CPL_INSERT_BATCH_SIZE = 2000

    def _flush_cpl_batch():
        """Insert the currently buffered CPLList rows and backfill cpl_id
        into cpl_map, but ONLY for the keys returned by THIS batch. Since
        batches are processed in file order, a later batch's cpl_id for a
        duplicate key correctly overwrites an earlier one's (preserving
        "last occurrence in file wins"). Iterating the full cpl_map here
        instead would wrongly null out cpl_ids set by earlier batches for
        keys absent from the current batch.
        """
        if not cpl_rows_to_insert:
            return
        stmt = pg_insert(CPLList).values(cpl_rows_to_insert).returning(
            CPLList.cpl_id,
            CPLList.manufacturer_name,
            CPLList.manufacturer_part_number,
        )
        result = db.execute(stmt).all()
        for cid, m, mpn in result:
            key = (str(m).strip().upper(), str(mpn).strip().upper())
            if key in cpl_map:
                cpl_map[key]["cpl_id"] = cid
        cpl_rows_to_insert.clear()

    notify("Processing CPL rows...", 40)
    processed_rows = 0
    cpl_rows_to_insert = []
    # Iterate the DataFrame directly instead of df.to_dict("records"), which
    # would materialize a second full copy of every row as a Python dict
    # before the loop even starts.
    for _, row in df.iterrows():
        processed_rows += 1
        if processed_rows % 500 == 0:
            notify(f"Processing CPL rows ({processed_rows}/{total_rows})...", 40 + int(20 * processed_rows / total_rows))

        mfr_name = normalize_upper(row.get("manufacturer"))
        part_number = normalize_upper(row.get("part_number"))

        if not part_number:
            continue

        pn_key = normalize_upper(part_number)

        # Fallback for missing manufacturer
        if not mfr_name:
            matching_product = part_number_map.get(pn_key)
            if matching_product:
                mfr_name = normalize_upper(matching_product.manufacturer)

        key = product_identity(mfr_name, part_number)

        if not key:
            continue

        product = product_map.get(key)
        price = parse_price(row.get("commercial_list_price_(gv)"))
        desc = clean(row.get("product_description"))
        coo = normalize_upper(row.get("country_of_origin_(coo)"))

        name = clean(row.get("product_name"))
        if not name and product:
            name = product.item_name

        cpl_rows_to_insert.append({
            "client_id": client_id,
            "manufacturer_name": mfr_name,
            "manufacturer_part_number": part_number,
            "item_name": name,
            "item_description": desc,
            "commercial_list_price": price,
            "origin_country": coo,
            "uploaded_by": user.user_id,
        })

        cpl_map[key] = {
            "price": price,
            "description": desc,
            "name": name,
        }

        if len(cpl_rows_to_insert) >= CPL_INSERT_BATCH_SIZE:
            _flush_cpl_batch()

    # Flush whatever remains in the final partial batch
    _flush_cpl_batch()

    summary = {
        "new_products": 0,
        "removed_products": 0,
        "price_increase": 0,
        "price_decrease": 0,
        "description_changed": 0,
        "name_changed": 0,
        "no_change": 0,
    }

    processed_keys = set()
    total_map_keys = len(cpl_map)
    processed_map_keys = 0

    # Same rationale as CPL_INSERT_BATCH_SIZE above: a single product can
    # generate multiple action rows (price + description + name changes
    # simultaneously), so this list can grow to several times the row
    # count if never flushed. These are plain inserts with no RETURNING
    # dependency elsewhere in this function, so they can be flushed
    # (execute, not commit) as soon as a batch fills up.
    ACTION_INSERT_BATCH_SIZE = 2000
    modification_actions_to_insert = []

    def _flush_actions_batch():
        if not modification_actions_to_insert:
            return
        db.execute(insert(ModificationAction).values(modification_actions_to_insert))
        modification_actions_to_insert.clear()

    notify("Analyzing modifications...", 60)
    for key, cpl_data in cpl_map.items():
        processed_map_keys += 1
        if processed_map_keys % 500 == 0:
            notify(f"Analyzing modifications ({processed_map_keys}/{total_map_keys})...", 60 + int(30 * processed_map_keys / total_map_keys))

        cpl_id = cpl_data.get("cpl_id")
        product = product_map.get(key)

        if not product:

            summary["new_products"] += 1

            modification_actions_to_insert.append({
                "user_id": user.user_id,
                "client_id": client_id,
                "job_id": job_id,
                "cpl_id": cpl_id,
                "product_id": None,
                "action_type": "NEW_PRODUCT",
                "old_price": None,
                "new_price": cpl_data["price"],
                "old_description": None,
                "new_description": cpl_data["description"],
                "old_name": None,
                "new_name": cpl_data["name"],
                "number_of_items_impacted": 1,
            })

            if len(modification_actions_to_insert) >= ACTION_INSERT_BATCH_SIZE:
                _flush_actions_batch()

            continue

        processed_keys.add(key)

        old_price = product.commercial_price
        new_price = cpl_data["price"]

        old_desc = product.item_description
        new_desc = cpl_data["description"]

        old_name = product.item_name
        new_name = cpl_data["name"]

        price_changed = old_price != new_price
        desc_changed = safe_compare(old_desc, new_desc)
        name_changed = safe_compare(old_name, new_name)

        actions_created = False

        if price_changed:
            if old_price is None or (new_price is not None and new_price > old_price):
                action_type = "PRICE_INCREASE"
                summary["price_increase"] += 1
            else:
                action_type = "PRICE_DECREASE"
                summary["price_decrease"] += 1

            # Every dict appended to modification_actions_to_insert must
            # declare the SAME set of keys: this list is bulk-inserted via
            # insert(ModificationAction).values([...]), and SQLAlchemy
            # compiles one statement for the whole batch. A row that omits
            # a key another row in the same batch provides raises
            # "explicitly rendered as a bound parameter... a Python-side
            # value is required" - so irrelevant fields are set to None
            # explicitly rather than left out, matching NEW_PRODUCT/
            # NO_CHANGE/REMOVED_PRODUCT below.
            modification_actions_to_insert.append({
                "user_id": user.user_id,
                "client_id": client_id,
                "job_id": job_id,
                "cpl_id": cpl_id,
                "product_id": product.product_id,
                "action_type": action_type,
                "old_price": old_price,
                "new_price": new_price,
                "old_description": None,
                "new_description": None,
                "old_name": None,
                "new_name": None,
                "number_of_items_impacted": 1,
            })
            actions_created = True


        if desc_changed:
            summary["description_changed"] += 1

            modification_actions_to_insert.append({
                "user_id": user.user_id,
                "client_id": client_id,
                "job_id": job_id,
                "cpl_id": cpl_id,
                "product_id": product.product_id,
                "action_type": "DESCRIPTION_CHANGE",
                "old_price": None,
                "new_price": None,
                "old_description": old_desc,
                "new_description": new_desc,
                "old_name": None,
                "new_name": None,
                "number_of_items_impacted": 1,
            })
            actions_created = True


        if name_changed:
            summary["name_changed"] += 1

            modification_actions_to_insert.append({
                "user_id": user.user_id,
                "client_id": client_id,
                "job_id": job_id,
                "cpl_id": cpl_id,
                "product_id": product.product_id,
                "action_type": "NAME_CHANGE",
                "old_price": None,
                "new_price": None,
                "old_description": None,
                "new_description": None,
                "old_name": old_name,
                "new_name": new_name,
                "number_of_items_impacted": 1,
            })
            actions_created = True


        if not actions_created:
            summary["no_change"] += 1
            modification_actions_to_insert.append({
                "user_id": user.user_id,
                "client_id": client_id,
                "job_id": job_id,
                "cpl_id": cpl_id,
                "product_id": product.product_id,
                "action_type": "NO_CHANGE",
                "old_price": product.commercial_price,
                "new_price": cpl_data["price"],
                "old_description": product.item_description,
                "new_description": cpl_data["description"],
                "old_name": product.item_name,
                "new_name": cpl_data["name"],
                "number_of_items_impacted": 1,
            })

        if len(modification_actions_to_insert) >= ACTION_INSERT_BATCH_SIZE:
            _flush_actions_batch()

    notify("Processing removed products...", 95)
    for key, product in product_map.items():

        if key not in processed_keys:

            summary["removed_products"] += 1

            modification_actions_to_insert.append({
                "user_id": user.user_id,
                "client_id": client_id,
                "job_id": job_id,
                "cpl_id": None,
                "product_id": product.product_id,
                "action_type": "REMOVED_PRODUCT",
                "old_price": product.commercial_price,
                "new_price": None,
                "old_description": product.item_description,
                "new_description": None,
                "old_name": product.item_name,
                "new_name": None,
                "number_of_items_impacted": 1,
            })

            if len(modification_actions_to_insert) >= ACTION_INSERT_BATCH_SIZE:
                _flush_actions_batch()

    # Flush whatever remains in the final partial batch
    _flush_actions_batch()

    notify("Saving results...", 98)
    db.commit()

    notify("Analysis complete", 100)

    return CPLUploadResponse.model_validate({
        "job_id": job_id,
        "client_id": client_id,
        "status": "pending",
        "summary": summary,
        "next_step": "Approve or reject job",
    })
