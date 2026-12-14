import random
import time
from typing import Any

import sqlalchemy.exc
from catalog_metadata.ht_indexer_config import MAX_ITEM_IDS
from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_mysql import HTMysql

logger = get_ht_logger(name=__name__)

# Constants governing database retry and backoff
DATABASE_MAX_RETRIES = 4
DATABASE_SLEEP_BASE_MS = 250
DATABASE_SLEEP_MAX_JITTER_MS = 250


def create_coll_id_field(large_coll_id_result: list[dict[str, Any]]) -> dict[str, Any]:
    if len(large_coll_id_result) > 0:
        # Obtain the list with the unique coll_id from the result
        return {"coll_id": sorted(set([item.get("MColl_ID") for item in large_coll_id_result]))}
    else:
        return {"coll_id": [0]}


"""
def create_ht_heldby_brlm_field(heldby_brlm: list[dict[str, Any]]) -> dict[str, Any]:
    list_brl_members = [member_id.get("member_id") for member_id in heldby_brlm]
    return {"ht_heldby_brlm": list_brl_members}


def create_ht_heldby_field(heldby_brlm: list[dict[str, Any]]) -> dict[str, Any]:
    list_brl_members = [member_id.get("member_id") for member_id in heldby_brlm]
    return {"ht_heldby": list_brl_members}
"""


def extract_namespace_and_id(document_id: str) -> tuple[str | None, str | None]:
    """
    Extracts the namespace and the id from a given document id string.
    The namespace is defined as the characters before the first period.
    The id is the remainder of the string after the first period.

    :param document_id: The document id string to extract from.
    :return: A tuple containing the namespace and the id.
    """
    parts = document_id.split(".", 1)  # Split at the first period only
    namespace = parts[0] if parts else None
    ht_id = parts[1] if len(parts) > 1 else None
    return namespace, ht_id


class MysqlMetadataExtractor:
    def __init__(self, db_conn: HTMysql):
        self.mysql_obj = db_conn

    def add_large_coll_id_field(self, doc_id: str) -> list[dict[str, Any]]:
        """
        Get the list of coll_ids for the given id that are large so those
        coll_ids can be added as <coll_id> fields of the Solr doc.

        So, if sync-i found an id to have, erroneously, a *small* coll_id
        field in its Solr doc and queued it for re-indexing, this routine
        would create a Solr doc not containing that coll_id among its
        <coll_id> fields.
        """

        query_item_in_large_coll = (
            "SELECT mb_item.MColl_ID "
            "FROM mb_coll_item mb_item, mb_collection mb_coll "
            "WHERE mb_item.extern_item_id=:doc_id "
            "AND mb_item.MColl_ID = mb_coll.MColl_ID "
            "AND mb_coll.num_items > :max_item_ids "
        )
        params = {"doc_id": doc_id, "max_item_ids": MAX_ITEM_IDS}

        logger.info("MySQL query", ht_id=doc_id, query=query_item_in_large_coll, params=params)
        return self._run_query(doc_id, query_item_in_large_coll, params=params)

    def add_rights_field(self, doc_id: str) -> list[dict[str, Any]]:

        namespace, _id = extract_namespace_and_id(doc_id)

        query = "SELECT * FROM rights_current WHERE namespace=:namespace AND id=:id"
        params = {"namespace": namespace, "id": _id}
        logger.info("MySQL query", ht_id=doc_id, query=query, params=params)
        return self._run_query(doc_id, query, params=params)

    """
    def add_ht_heldby_field(self, doc_id: str) -> list[dict[str, Any]]:
        query = "SELECT member_id FROM holdings_htitem_htmember WHERE volume_id=:doc_id"
        params = {"doc_id": doc_id}

        logger.info("MySQL query", ht_id=doc_id, query=query, params=params)
        # ht_heldby is a list of institutions
        return self._run_query(doc_id, query, params=params)

    def add_heldby_brlm_field(self, doc_id: str) -> list[dict[str, Any]]:
        query = "SELECT member_id FROM holdings_htitem_htmember WHERE volume_id=:doc_id AND access_count > 0"
        params = {"doc_id": doc_id}

        logger.info("MySQL query", ht_id=doc_id, query=query, params=params)
        return self._run_query(doc_id, query, params=params)
    """

    def retrieve_mysql_data(self, doc_id: str) -> dict[str, Any]:
        entry: dict[str, Any] = {}
        logger.info("Retrieving data from MySql", ht_id=doc_id)

        doc_rights = self.add_rights_field(doc_id)

        # Only one element
        if len(doc_rights) == 1:
            entry.update({"rights": doc_rights[0].get("attr")})

        # TODO: Avoid indexing holdings data in full-text search right now -> We'll revision this decision as a different epic
        """
        # It is a list of members, if the query result is empty, the field does not appear in Solr index
        ht_heldby = self.add_ht_heldby_field(doc_id)
        if len(ht_heldby) > 0:
            entry.update(create_ht_heldby_field(ht_heldby))

        # It is a list of members, if the query result is empty, the field does not appear in Solr index
        heldby_brlm = self.add_heldby_brlm_field(doc_id)
        
        if len(heldby_brlm) > 0:
            entry.update(create_ht_heldby_brlm_field(heldby_brlm))
        
        """
        # It is a list of coll_id, if the query result is empty, the value of this field in Solr index will be [0]
        large_coll_id_result = self.add_large_coll_id_field(doc_id)
        entry.update(create_coll_id_field(large_coll_id_result))

        return entry

    def _run_query(
        self, doc_id: str, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Private method for talking to mariadb, retrying transient errors"""
        result = []
        for retry in range(DATABASE_MAX_RETRIES + 1):
            try:
                if retry > 0:
                    # NOTE: this will probably need to be fine-tuned.
                    # There are recommendations around tuning the base delay and number of retries
                    # to the underlying exception data. (Too close to the bare metal
                    # for this consumer class, probably.)
                    # Delay is base_delay_ms x {2, 4, 8} plus jitter of 1-250ms
                    # First retry: 501-750ms
                    # Second retry: 1001-1250ms
                    # Third retry: 2001-2250ms
                    # Fourth retry: 4001-4250ms
                    sleep_ms = (DATABASE_SLEEP_BASE_MS * 2**retry) + random.randint(
                        1, DATABASE_SLEEP_MAX_JITTER_MS
                    )
                    logger.info(f"MySQL retry {retry}", ht_id=doc_id, query=query, params=params)
                    time.sleep(sleep_ms / 1000)
                result = self.mysql_obj.query_mysql(query, params=params)
                # Success, we're done.
                break
            except (sqlalchemy.exc.OperationalError, sqlalchemy.exc.TimeoutError) as err:
                if retry >= DATABASE_MAX_RETRIES:
                    logger.warning(
                        f"database retries exhausted: {err}.", ht_id=doc_id, exc_info=True
                    )
                    raise
        return result
