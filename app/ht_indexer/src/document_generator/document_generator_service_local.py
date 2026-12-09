import argparse
import json
import os
from typing import Any

from catalog_metadata.ht_indexer_config import DOCUMENT_LOCAL_PATH
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_settings import QueueSettings
from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_mysql import HtMysql

from .document_generator_service import DocumentGeneratorService
from .generator_arguments import GeneratorServiceArguments

logger = get_ht_logger(name=__name__)


class DocumentGeneratorServiceLocal(DocumentGeneratorService):
    def __init__(
        self,
        db_conn: HtMysql,
        src_queue_settings: QueueSettings,
        document_local_path: str | None = DOCUMENT_LOCAL_PATH,
        document_repository: str = "local",
        document_local_folder: str = "indexing_data",
        tgt_local: bool = True,
        *,
        queue_connection: QueueConnection,
    ):
        """
        This class is responsible to retrieve from the queue a message with metadata at item level and generates
        the full text search entry and publish the document in a local folder

        :param db_conn: Mysql connection
        :param src_queue_settings: Queue parameters for retrieving messages from the queue
        :param document_local_path: Path of the folder where the documents (.xml file to index) are stored.
        :param document_local_folder: Folder where the documents are stored
        :param document_repository: The plain text of the item is in the local or remote repository
        :param tgt_local: Indicates if the document will be published in a queue or locally
        :param queue_connection: Open connection for the source queue; close() closes it
        """

        super().__init__(
            db_conn,
            src_queue_settings,
            None,
            document_repository=document_repository,
            tgt_local=tgt_local,
            queue_connection=queue_connection,
        )

        self.document_local_folder = document_local_folder
        # A caller explicitly passing document_local_path=None (e.g. an unset CLI arg) would
        # otherwise override this parameter's own default.
        self.document_local_path = document_local_path or DOCUMENT_LOCAL_PATH

        # Create the directory to load the JSON files if it does not exit
        try:
            os.makedirs(
                os.path.join(os.path.abspath(self.document_local_path), document_local_folder)
            )
        except FileExistsError:
            pass

    def publish_document(self, content: dict[str, Any] | None = None) -> None:
        """
        Right now, the entry is saved in a file and, but it could be published in a queue
        """
        if content is None:
            raise ValueError("content is required")
        file_name = content.get("id")

        file_path = (
            f"{os.path.join(self.document_local_path, self.document_local_folder)}/{file_name}.json"
        )
        with open(file_path, "w") as f:
            json.dump(content, f)
        logger.info("created file", filename=file_name, path=file_path)


def main() -> None:
    """This script will process the remaining documents in the queue and generate the full-text search documents in
    a local computer. Each stage is process in sequence."""

    # 1. Retrieve the documents from the queue AND # 2. Generate the full text search entry AND
    # 3. Publish the document in a local folder

    parser = argparse.ArgumentParser()

    init_args_obj = GeneratorServiceArguments(parser)

    # With --tgt_local the arguments open no connection, so open the one the consumer needs
    queue_connection = init_args_obj.queue_connection or QueueConnection(
        init_args_obj.src_queue_settings
    )
    # Generate full-text search document in a local folder
    document_generator_service = DocumentGeneratorServiceLocal(
        init_args_obj.db_conn,
        init_args_obj.src_queue_settings,
        document_local_path=init_args_obj.document_local_path,
        document_repository=init_args_obj.document_repository,
        document_local_folder="indexing_data",
        tgt_local=init_args_obj.tgt_local,
        queue_connection=queue_connection,
    )
    try:
        document_generator_service.start_consuming()
    finally:
        document_generator_service.close()


if __name__ == "__main__":
    main()
