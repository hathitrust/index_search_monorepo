import argparse
import copy
import json
import sys
import time
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Final

import requests
from catalog_metadata.catalog_metadata import CatalogItemMetadata, CatalogRecordMetadata
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_producer import PublishConnectionError, QueueProducer
from ht_queue_service.queue_settings import QueueSettings
from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_solr import HTSolrConnection
from ht_utils.ht_utils import split_into_batches
from ht_utils.query_maker import make_solr_term_query

from document_retriever_service.failure_classifier import (
    FailureKind,
    MessageSerializationError,
    classify_failure,
    failure_log_fields,
    queue_setup_failure,
)
from document_retriever_service.retriever_arguments import RetrieverServiceArguments
from document_retriever_service.retriever_services_utils import RetrieverServicesUtils

logger = get_ht_logger(name=__name__)

SOLR_BATCH_SIZE = 200  # The chunk size is 200, because Solr will fail with the status code 414. The chunk size was determined
# by testing the Solr query with different values (e.g., 100-500 and with 200 ht_ids it worked.


@dataclass(frozen=True)
class PublishCounts:
    """How many items were published to the queue, how many failed (catalog metadata error or
    publish error) and how many requested ht_ids Catalog did not return (item mode only)."""

    published: int = 0
    failed: int = 0
    not_found: int = 0
    # failed split by FailureKind, so the summary can say whether a rerun would help. Build
    # failures with PublishCounts.failures() so the values always add up to failed.
    failed_by_kind: Mapping[FailureKind, int] = field(default_factory=dict)

    def __add__(self, other: PublishCounts) -> PublishCounts:
        failed_by_kind = Counter(self.failed_by_kind)
        failed_by_kind.update(other.failed_by_kind)
        return PublishCounts(
            self.published + other.published,
            self.failed + other.failed,
            self.not_found + other.not_found,
            dict(failed_by_kind),
        )

    @classmethod
    def failures(cls, exc: Exception, count: int = 1) -> PublishCounts:
        """count items that failed because of exc, under exc's FailureKind."""
        return cls.of_kind(classify_failure(exc), count)

    @classmethod
    def of_kind(cls, kind: FailureKind, count: int = 1) -> PublishCounts:
        """count failed items under the given FailureKind."""
        if count <= 0:
            return cls()
        return cls(failed=count, failed_by_kind={kind: count})


def failed_by_kind_fields(
    failed_by_kind: Mapping[FailureKind, int], prefix: str = "failed"
) -> dict[str, int]:
    """Run summary log fields: one <prefix>_<kind> count per FailureKind, e.g. failed_transient.

    Every kind is present, 0 included, so the summary line always has the same shape.
    """
    return {f"{prefix}_{kind.value}": failed_by_kind.get(kind, 0) for kind in FailureKind}


class RunStoppedEarlyError(Exception):
    """A run stopped part-way through (the original error is the __cause__).

    Carries what the run did before it stopped, so a caller does not count items that were
    already published as failed.

    :param counts: what was published, failed and not found in Catalog before the failure
    :param unprocessed: ids not processed, including the chunk whose request failed
    :param not_attempted: how many of the unprocessed ids were never tried (the rest are the
        chunk that failed)
    """

    def __init__(
        self, message: str, counts: PublishCounts, unprocessed: int, not_attempted: int = 0
    ) -> None:
        super().__init__(message)
        self.counts = counts
        self.unprocessed = unprocessed
        self.not_attempted = not_attempted

    @property
    def cause(self) -> Exception:
        """The original error, which decides the FailureKind of the unprocessed ids."""
        return self.__cause__ if isinstance(self.__cause__, Exception) else self

    def failed_counts(self, more_not_attempted: int = 0) -> PublishCounts:
        """Count the unprocessed ids as failed, by kind.

        The ids that were tried take the cause's kind. The ids never tried (plus
        more_not_attempted, ids the caller never sent) say nothing about the records: if the
        cause was a bad record they are TRANSIENT, so the summary still shows a rerun would help.
        """
        kind = classify_failure(self.cause)
        untried_kind = FailureKind.TRANSIENT if kind is FailureKind.PERMANENT else kind
        return PublishCounts.failures(
            self.cause, self.unprocessed - self.not_attempted
        ) + PublishCounts.of_kind(untried_kind, self.not_attempted + more_not_attempted)


class SolrRetrievalError(RunStoppedEarlyError):
    """A Solr request failed part-way through a run."""


class QueueConnectionLostError(RunStoppedEarlyError):
    """The queue connection was lost while publishing. The producer does not reconnect, so the
    run stops: the remaining ids would fail the same way."""

    @property
    def cause(self) -> Exception:
        """Without a recorded cause, the connection loss itself is the cause (transient)."""
        if isinstance(self.__cause__, Exception):
            return self.__cause__
        return PublishConnectionError(str(self))


# Log event for each id not published because the queue connection was lost
UNPUBLISHED_EVENT = "Not published: queue connection lost"


def log_unpublished_ids(ids: Iterable[str], by_field: str, exc: Exception) -> None:
    """Log one error per id that was not published because the queue connection was lost.

    Logs are the only record of failed items, so each id gets its own line with the id field
    every service uses: ht_id for an item, record_id for a Catalog record (ETT-2018), and the
    failure fields of exc, the error that lost the connection.
    """
    id_field = "record_id" if by_field == "record" else "ht_id"
    fields = failure_log_fields(exc)
    for item_id in ids:
        logger.error(UNPUBLISHED_EVENT, **{id_field: item_id}, **fields)


@dataclass
class ChunkMetadata:
    """Items built from one Solr response, and the ht_ids whose catalog metadata failed."""

    items: list[CatalogItemMetadata] = field(default_factory=list)
    failed: dict[str, Exception] = field(default_factory=dict)  # ht_id -> error


class DocumentRetrieverEvent:
    """Constants for logger.info and logger.error events"""

    CHUNK_METADATA_INFO_EVENT: Final[str] = "chunk_metadata"
    GENERATE_METADATA_INFO_EVENT: Final[str] = "generate_metadata"
    MAIN_INFO_EVENT: Final[str] = "main"
    MAIN_SUMMARY_INFO_EVENT: Final[str] = "main_summary"
    NOTHING_TO_PROCESS_INFO_EVENT: Final[str] = "nothing_to_process"
    PUBLISHING_DOCUMENT_INFO_EVENT: Final[str] = "publishing_document"
    THREADS_DONE_INFO_EVENT: Final[str] = "threads_done"


# TODO consider renaming? DocumentRetrieverQueueService? CatalogRetrieverQueueService?
class FullTextSearchRetrieverQueueService:
    """
    This class is responsible to retrieve the documents from the Catalog and generate the full text search entry
    There are three main use cases:
        1- Retrieve all the items of a record in the Catalog - the query will contain the id of the record
        2- Retrieve a specific item of a record in the Catalog - the query will contain the ht_id of the item
        3- Retrieve all the items of all the records in the Catalog - the query will be *:*
    By default, the query is None, then an error will be raised if the query is not provided
    All the entries are published in a queue
    """

    def __init__(
        self,
        queue_settings: QueueSettings,
        solr_conn: HTSolrConnection,
        solr_retriever_query_params: dict[str, Any],
    ):

        self.solr_retriever_query_params = solr_retriever_query_params
        self.solr_connection = solr_conn

        # Queue configuration
        self.queue_settings = queue_settings

    @staticmethod
    def get_queue_producer(queue_settings: QueueSettings) -> QueueProducer:
        """Establish a connection to the queue to publish the documents

        :raises PublishConnectionError: when RabbitMQ cannot be reached
        :raises Exception: any other error building the producer (e.g. invalid settings)
        """
        queue_connection: QueueConnection | None = None
        try:
            queue_connection = QueueConnection(queue_settings)
            return QueueProducer(queue_settings, queue_connection=queue_connection)

        except Exception:
            if queue_connection is not None:
                queue_connection.close()
            raise

    @staticmethod
    def generate_metadata(record: CatalogItemMetadata) -> tuple[dict[str, Any], str]:
        """Generate the metadata and the ht_id of the document to be published in the queue"""

        item_id = record.ht_id
        # TODO: setting this as a @classmethod would let us use `cls` instead of spelling
        # out the class name.
        logger.info(DocumentRetrieverEvent.GENERATE_METADATA_INFO_EVENT, ht_id=item_id)

        item_metadata = record.metadata
        item_metadata["ht_id"] = item_id

        return item_metadata, item_id

    @staticmethod
    def publishing_documents(
        queue_producer_conn: QueueProducer | None,
        result: list[CatalogItemMetadata],
        metadata_failures: dict[str, Exception] | None = None,
    ) -> PublishCounts:
        counts = PublishCounts()
        # Metadata failures are never published; count them as failed. They are already
        # logged by _fail_metadata (called from generate_chunk_metadata), so don't log again.
        metadata_counts = PublishCounts()
        for error in (metadata_failures or {}).values():
            metadata_counts += PublishCounts.failures(error)

        for index, record in enumerate(result):
            item_metadata, item_id = FullTextSearchRetrieverQueueService.generate_metadata(record)
            logger.info(DocumentRetrieverEvent.PUBLISHING_DOCUMENT_INFO_EVENT, ht_id=item_id)

            try:
                if queue_producer_conn is None:
                    # Same as losing the connection: every item would fail, so stop the run
                    raise PublishConnectionError("Unable to establish a queue connection")
                RetrieverServicesUtils.publish_document(queue_producer_conn, item_metadata)
                counts += PublishCounts(published=1)

            except PublishConnectionError as e:
                # The producer does not reconnect, so every remaining item would fail the same
                # way. Stop the run: the caller counts the rest of the ids as failed.
                remaining = len(result) - index
                logger.error(
                    "Connection lost, stopping the run",
                    ht_id=item_id,
                    not_published=remaining,
                    **failure_log_fields(e),
                )
                # The failing item is logged above; log the items after it too
                log_unpublished_ids([later.ht_id for later in result[index + 1 :]], "item", e)
                raise QueueConnectionLostError(
                    f"Queue connection lost publishing ht_id={item_id}",
                    counts + metadata_counts,
                    remaining,
                ) from e

            except Exception as e:
                error = e
                if isinstance(e, TypeError | ValueError):
                    # The producer documents these as "cannot be serialized to JSON"
                    error = MessageSerializationError(str(e))
                    error.__cause__ = e
                logger.error(
                    "Error in publishing document", ht_id=item_id, **failure_log_fields(error)
                )
                counts += PublishCounts.failures(error)

        return counts + metadata_counts

    def retrieve_documents_from_solr(self, solr_query: str) -> requests.Response:
        """Function to retrieve documents from Solr
        :param solr_query:
        :return: response from Solr
        """

        chunk_solr_params = copy.deepcopy(self.solr_retriever_query_params)

        chunk_solr_params["fq"] = solr_query

        try:
            return self.solr_connection.query_stream(chunk_solr_params)
        except requests.exceptions.RequestException as e:
            logger.error("Error in Catalog Solr query", **failure_log_fields(e))
            raise e

    @staticmethod
    def generate_chunk_metadata(
        chunk: list[str], solr_output: dict[str, Any], by_field: str = "item"
    ) -> ChunkMetadata:
        """Generate the metadata for the documents

        A metadata error fails only the affected ht_ids: one item if building that item fails,
        or every item of the record (only the requested ones in item mode) if the record fails.

        :param chunk: list of documents to process
        :param solr_output: response from Solr
        :param by_field: field to search by (item=ht_id or record=id)
        :return: the items built, and the ht_ids whose metadata failed
        """

        chunk_metadata = ChunkMetadata()
        requested = set(chunk)
        for record in (solr_output.get("response") or {}).get("docs", []):
            item_ids: list[str] = record.get("ht_id") or []
            if by_field != "record":
                # Query was by ht_id: keep only the requested items, not every item of the record
                item_ids = [item_id for item_id in item_ids if item_id in requested]

            try:
                # Object that maps the record with their Catalog metadata
                catalog_record_metadata = CatalogRecordMetadata(record)
            except Exception as e:
                FullTextSearchRetrieverQueueService._fail_metadata(chunk_metadata, item_ids, e)
                continue

            for item_id in item_ids:
                try:
                    chunk_metadata.items.append(
                        RetrieverServicesUtils.get_catalog_object(item_id, catalog_record_metadata)
                    )
                except Exception as e:
                    FullTextSearchRetrieverQueueService._fail_metadata(chunk_metadata, [item_id], e)
        return chunk_metadata

    @staticmethod
    def _fail_metadata(chunk_metadata: ChunkMetadata, item_ids: list[str], e: Exception) -> None:
        """Record and log the ht_ids whose catalog metadata could not be built."""
        for item_id in item_ids:
            chunk_metadata.failed[item_id] = e
            logger.error(
                "Error in building catalog metadata for document",
                ht_id=item_id,
                **failure_log_fields(e),
            )

    @staticmethod
    def log_ht_ids_not_in_catalog(
        chunk: list[str],
        record_metadata_list: list[CatalogItemMetadata],
        failed_ht_ids: Collection[str] = (),
    ) -> set[str]:
        """Log the ht_ids requested in the chunk that Catalog did not return.
        Only valid when the chunk holds ht_ids (by_field != "record").

        :param chunk: list of ht_ids sent to Solr
        :param record_metadata_list: items returned by Catalog
        :param failed_ht_ids: ht_ids Catalog returned but whose metadata failed; not missing
        :return: set of ht_ids not found in Catalog
        """
        missing = (
            set(chunk) - {record.ht_id for record in record_metadata_list} - set(failed_ht_ids)
        )
        for item_id in sorted(missing):
            logger.error(
                "Error in retrieving document",
                ht_id=item_id,
                error="FullTextSearchRetrieverQueueService_not found in Catalog",
            )
        return missing

    def full_text_search_retriever_service(
        self, initial_documents: list[str], by_field: str = "item"
    ) -> PublishCounts:
        """
        This method is used to retrieve the documents from the Catalog and generate the full text search entry
        If the Solr is not available (including a request timeout), a SolrRetrievalError is raised
        and the process will be stopped

        We run Solr queries in batch
        Each batch will retrieve 200 documents because Solr will fail with the status code 414
        if the URI is too Long.

        :return: total of items published, failed and not found in Catalog, across all chunks
        """

        if self.queue_settings is None:
            raise RuntimeError("queue_settings is required")

        # Create a connection to the queue to produce messages
        try:
            queue_producer = FullTextSearchRetrieverQueueService.get_queue_producer(
                self.queue_settings
            )
        except Exception as e:
            # No producer: every item would fail the same way, so stop before querying Solr.
            # An unreachable broker is transient; a refused login or invalid settings is config.
            cause = queue_setup_failure(e)
            logger.error(
                "Unable to set up the queue, stopping the run", **failure_log_fields(cause)
            )
            log_unpublished_ids(initial_documents, by_field, cause)
            raise QueueConnectionLostError(
                f"Unable to set up the queue: {e}", PublishCounts(), len(initial_documents)
            ) from cause

        try:
            counts = PublishCounts()
            processed = 0

            # As we have a long list of ht_ids/ids, the recommendation is to split the list of documents into chunks
            # and create query batch to avoid the Solr URI too long error.
            # The chunk size is 200, because Solr will fail with the status code 414. The chunk size was determined
            # by testing the Solr query with different values (e.g., 100-500 and with 200 ht_ids it worked.

            # Create chunk of documents to process according to the Solr query batch size
            for chunk in split_into_batches(initial_documents, SOLR_BATCH_SIZE):
                # Build the query to retrieve the total of documents to process
                query = make_solr_term_query(chunk, by_field)

                # Retrieve the documents from Solr
                try:
                    response = self.retrieve_documents_from_solr(query)
                except requests.exceptions.RequestException as e:
                    raise SolrRetrievalError(
                        f"Solr request failed after {processed} of {len(initial_documents)} ids: {e}",
                        counts,
                        len(initial_documents) - processed,
                        # Only this chunk was sent to Solr; the ids after it were never tried
                        not_attempted=len(initial_documents) - processed - len(chunk),
                    ) from e
                output = json.loads(response.content.decode("utf-8"))

                # Generate the metadata for the documents
                start_time = time.time()
                chunk_metadata = FullTextSearchRetrieverQueueService.generate_chunk_metadata(
                    chunk, output, by_field
                )

                # In record mode the chunk holds record ids, so it can't be compared with ht_ids
                if by_field != "record":
                    not_found = FullTextSearchRetrieverQueueService.log_ht_ids_not_in_catalog(
                        chunk, chunk_metadata.items, chunk_metadata.failed
                    )
                    counts += PublishCounts(not_found=len(not_found))

                logger.info(
                    DocumentRetrieverEvent.CHUNK_METADATA_INFO_EVENT,
                    total_items=len(chunk_metadata.items),
                    total_time=(time.time() - start_time),
                )

                # Publish the documents in the queue; metadata failures are recorded as failed
                try:
                    counts += FullTextSearchRetrieverQueueService.publishing_documents(
                        queue_producer, chunk_metadata.items, chunk_metadata.failed
                    )
                except QueueConnectionLostError as e:
                    # Stop: no more Solr requests for chunks that cannot be published
                    after_chunk = len(initial_documents) - processed - len(chunk)
                    log_unpublished_ids(
                        initial_documents[processed + len(chunk) :], by_field, e.cause
                    )
                    raise QueueConnectionLostError(
                        str(e), counts + e.counts, e.unprocessed + after_chunk
                    ) from e.__cause__
                processed += len(chunk)

            return counts
        finally:
            # Ensure the connection is closed
            queue_producer.queue_connection.close()


def run_retriever_service_threads(
    list_documents: list[str],
    by_field: str,
    document_retriever_service: FullTextSearchRetrieverQueueService,
    max_workers: int,
) -> PublishCounts:
    """
    Run the retriever service across multiple threads.

    The number of threads is capped at MAX_WORKERS (currently 20) and defaults to
    `multiprocessing.cpu_count() * 2`.

    :param list_documents:
    :param by_field:
    :param document_retriever_service:
    :param max_workers: Number of threads to use
    :return: total of items published, failed and not found in Catalog. A batch whose thread
        failed counts all its ids as failed.
    """

    total_documents = len(list_documents)

    if total_documents <= 0:
        logger.info(DocumentRetrieverEvent.NOTHING_TO_PROCESS_INFO_EVENT)
        return PublishCounts()

    batch_size = round(total_documents / max_workers + 0.5)
    # Create batches for thread processing
    document_batches = [
        list_documents[i : i + batch_size] for i in range(0, total_documents, batch_size)
    ]

    start_time = time.time()
    counts = PublishCounts()

    # Use ThreadPoolExecutor instead of multiprocessing.Process
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        # Submit all tasks to the thread pool
        future_to_batch = {
            executor.submit(
                document_retriever_service.full_text_search_retriever_service,
                batch,
                by_field,
            ): batch
            for batch in document_batches
        }

        # Wait for all threads to complete and handle any exceptions
        for future in as_completed(future_to_batch):
            batch = future_to_batch[future]
            try:
                counts += future.result()  # This will raise an exception if the thread failed
                logger.debug(f"Successfully processed batch of {len(batch)} documents")
            except RunStoppedEarlyError as e:
                # Chunks published before the failure are counted as published, not failed
                logger.error(
                    f"Thread failed processing batch of {len(batch)} documents",
                    unprocessed=e.unprocessed,
                    **failure_log_fields(e.cause),
                )
                counts += e.counts + e.failed_counts()
            except Exception as e:
                logger.error(
                    f"Thread failed processing batch of {len(batch)} documents",
                    **failure_log_fields(e),
                )
                counts += PublishCounts.failures(e, len(batch))

    logger.info(
        DocumentRetrieverEvent.THREADS_DONE_INFO_EVENT, total_time=(time.time() - start_time)
    )
    return counts


def main() -> None:
    parser = argparse.ArgumentParser()

    init_args_obj = RetrieverServiceArguments(parser)

    # comma_separated_list("") returns [""], so drop blank ids before checking
    list_documents = [doc_id.strip() for doc_id in init_args_obj.list_documents if doc_id.strip()]
    if not list_documents:
        logger.error("--list_documents is required")
        sys.exit(1)

    document_retriever_service = FullTextSearchRetrieverQueueService(
        init_args_obj.queue_settings,
        init_args_obj.solr_catalog_conn,
        init_args_obj.solr_retriever_query_params,
    )

    by_field = init_args_obj.query_field

    logger.info(DocumentRetrieverEvent.MAIN_INFO_EVENT, total_items=len(list_documents))

    if init_args_obj.parallelize:
        counts = run_retriever_service_threads(
            list_documents,
            by_field,
            document_retriever_service,
            init_args_obj.max_workers,
        )
    else:
        try:
            counts = document_retriever_service.full_text_search_retriever_service(
                list_documents, by_field
            )
        except RunStoppedEarlyError as e:
            # Keep what was published before the failure, so the summary and exit code are right
            logger.error(
                "The run stopped early", unprocessed=e.unprocessed, **failure_log_fields(e.cause)
            )
            counts = e.counts + e.failed_counts()

    logger.info(
        DocumentRetrieverEvent.MAIN_SUMMARY_INFO_EVENT,
        published=counts.published,
        failed=counts.failed,
        not_found=counts.not_found,
        **failed_by_kind_fields(counts.failed_by_kind),
    )
    # Logs are the only record of failed items, so exit non-zero to let the caller know
    if counts.failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
