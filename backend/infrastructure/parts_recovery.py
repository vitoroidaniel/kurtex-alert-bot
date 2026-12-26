"""Recover deleted catalog rows inside the existing serialized catalog transaction."""
import uuid

from psycopg import sql
from psycopg.errors import IntegrityError

# These are the only tables that catalog deletion can remove records from.
TABLES = ("parts_manual_items", "parts_manual_photos", "parts_visual_gallery")


def prepare(conn, schema):
    """Install empty, typed recovery tables during migration only."""
    batches = sql.Identifier(schema, "parts_recovery_batches")
    conn.execute(sql.SQL("""
        CREATE TABLE {} (
            id text PRIMARY KEY, operation text NOT NULL, actor_id text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            restored_at timestamptz, restored_by text,
            item_count bigint NOT NULL, photo_count bigint NOT NULL, gallery_count bigint NOT NULL
        )
    """).format(batches))
    for table in TABLES:
        archive = sql.Identifier(schema, "recovery_" + table)
        conn.execute(sql.SQL("CREATE TABLE {} AS SELECT NULL::text AS batch_id, p.* FROM {} p WITH NO DATA")
                     .format(archive, sql.Identifier(schema, table)))
        conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN batch_id SET NOT NULL").format(archive))
        conn.execute(sql.SQL("CREATE INDEX ON {} (batch_id)").format(archive))


def archive(db, operation, actor_id, *, part_id=None, photo_id=None):
    batch = uuid.uuid4().hex
    counts = []
    for table in TABLES:
        if operation == "clear":
            where, args = "", ()
        elif operation == "delete" and part_id and table != "parts_visual_gallery":
            where = " WHERE id=%s" if table == "parts_manual_items" else " WHERE part_id=%s"
            args = (part_id,)
        elif operation == "photo" and photo_id and part_id and table == "parts_manual_photos":
            where, args = " WHERE part_id=%s AND id=%s", (part_id, photo_id)
        else:
            counts.append(0)
            continue
        query = sql.SQL("INSERT INTO {} SELECT %s, p.* FROM {} p" + where).format(
            sql.Identifier("recovery_" + table), sql.Identifier(table))
        counts.append(db.execute(query, (batch, *args)).rowcount)
    if (operation == "delete" and counts[0] != 1) or (operation == "photo" and counts[1] != 1):
        raise ValueError("Catalog changed before archiving.")
    if not any(counts):
        return
    db.execute("""INSERT INTO parts_recovery_batches
        (id,operation,actor_id,item_count,photo_count,gallery_count) VALUES(%s,%s,%s,%s,%s,%s)""",
        (batch, operation, str(actor_id), *counts))


def restore(db, batch, actor_id):
    from backend.infrastructure.auxiliary_domain_migration import PARTS
    from backend.storage.parts_manual_photos import MAX_PHOTOS
    entry = db.execute("SELECT * FROM parts_recovery_batches WHERE id=%s FOR UPDATE", (batch,)).fetchone()
    if not entry or entry["restored_at"] is not None:
        raise ValueError("Recovery batch is unavailable or already restored.")
    if db.execute("""SELECT 1 FROM recovery_parts_manual_items r
            JOIN parts_manual_items p ON p.part_number_norm=r.part_number_norm
            WHERE r.batch_id=%s AND r.part_number_norm<>'' LIMIT 1""", (batch,)).fetchone():
        raise ValueError("A part with this number already exists.")
    if entry["operation"] == "photo":
        photo = db.execute("SELECT part_id,position FROM recovery_parts_manual_photos WHERE batch_id=%s",
                           (batch,)).fetchone()
        if not photo or not db.execute("SELECT 1 FROM parts_manual_items WHERE id=%s",
                                       (photo["part_id"],)).fetchone():
            raise ValueError("Restore the parent part first.")
        count = db.execute("SELECT count(*) FROM parts_manual_photos WHERE part_id=%s",
                           (photo["part_id"],)).fetchone()[0]
        if count >= MAX_PHOTOS:
            raise ValueError("Manual photo limit reached.")
        db.execute("UPDATE parts_manual_photos SET position=position+1 WHERE part_id=%s AND position>=%s",
                   (photo["part_id"],photo["position"]))
    try:
        for table, key in zip(TABLES, ("item_count", "photo_count", "gallery_count")):
            columns = sql.SQL(",").join(map(sql.Identifier, PARTS[table].split()))
            statement = sql.SQL("INSERT INTO {} ({}) SELECT {} FROM {} WHERE batch_id=%s").format(
                sql.Identifier(table), columns, columns, sql.Identifier("recovery_" + table))
            if db.execute(statement, (batch,)).rowcount != entry[key]:
                raise ValueError("Incomplete recovery batch.")
    except IntegrityError as exc:
        raise ValueError("Recovery conflicts with current records.") from exc
    db.execute("UPDATE parts_recovery_batches SET restored_at=clock_timestamp(),restored_by=%s WHERE id=%s",
               (str(actor_id), batch))
    return {k: entry[k] for k in ("item_count", "photo_count", "gallery_count")}
