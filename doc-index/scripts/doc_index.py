#!/usr/bin/env python3
"""CLI entry point and compatibility imports for the scripting API."""
import sys
from pathlib import Path

# File-based integrations can load this entry point from outside the checkout.
# Keep sibling imports local to the loaded module, without changing sys.path.
if not __package__ and __name__ != "__main__" and str(Path(__file__).resolve().parent) not in sys.path:
    __path__ = [str(Path(__file__).resolve().parent)]
    __package__ = __name__
    sys.modules[__name__ + ".doc_index"] = sys.modules[__name__]

if __package__:
    from .index_arguments import (
        add_filters,
        add_json_flag,
        add_search_arguments,
        build_parser,
        format_human,
        parse_amount,
    )
    from .index_cache import (
        CACHE_NAME,
        cache_prefix,
        get_full_text,
        matching_cache_path,
        prune_cache,
        safe_cached_path,
        verified_cache,
        write_cache,
    )
    from .index_chunks import (
        document_type,
        make_chunks,
        markdown_sections,
        split_text,
        structured_pieces,
        summarize,
    )
    from .index_cli import main, run
    from .index_config import (
        CONFIG_NAME,
        CONTRACT_VERSION,
        DB_NAME,
        DEFAULT_CONFIG,
        EMBEDDING_PIPELINE_VERSION,
        ENTITY_FIELDS,
        EXTRA_TYPES,
        PARSER_VERSION,
        SCHEMA_VERSION,
        STATE_DIR_NAME,
        VERSION,
        Candidate,
        Chunk,
        CommandParser,
        DocIndexError,
        ParsedBlock,
        ParsedDocument,
        ParserError,
        Progress,
        UnsupportedParser,
        atomic_write_text,
        embedding_fingerprint,
        error_payload,
        json_dump,
        load_config,
        package_version,
        path_key,
        pipeline_fingerprint,
        redirected_path,
        relative_posix,
        resolve_root,
        storage_keys,
        utc_now,
        validate_state,
    )
    from .index_database import connect_db, create_database, ensure_current_schema, index_lock
    from .index_embeddings import (
        CURRENT_EMBEDDING,
        EMBEDDING_SCOPE,
        embed_index,
        embedding_cache_folder,
        embedding_coverage,
        embedding_status,
        embedding_windows,
        encode_vectors,
        load_embedding_model,
    )
    from .index_folders import (
        FolderUpdates,
        delete_file_chunks,
        insert_file_chunks,
        refresh_folder_branch,
        refresh_folder_record,
    )
    from .index_metadata import (
        apply_folder_summary,
        apply_metadata,
        enrichment_payload,
        enrichment_pending,
        folder_payload,
        folder_pending,
        get_file,
        metadata_version,
        normalized_evidence_text,
        read_json_input,
        validate_metadata_payload,
    )
    from .index_parsers import (
        W_NS,
        W,
        check_source_size,
        check_text_size,
        clean_cell,
        decode_text,
        docx_table,
        get_docling_converter,
        paragraph_heading_level,
        parse_csv,
        parse_document,
        parse_document_in_process,
        parse_docx,
        parse_pdf,
        parse_pdf_docling,
        parse_pdf_pypdf,
        parse_plain,
        parse_xls,
        parse_xlsx,
        remember_row,
        resolve_model_path,
        word_text,
        worker_request,
        xlsx_merges,
    )
    from .index_parsing import ParseCache, parse_stable_document
    from .index_scanner import excluded, file_system_id, hash_stable_file, is_reparse_or_link, scan_tree
    from .index_search import (
        SearchFilters,
        amount_value,
        effective_metadata,
        entity_date,
        extension_key,
        fts_query,
        parse_day,
        query_terms,
        result_from_row,
        search_index,
        semantic_ranked_rows,
        snippet,
    )
    from .index_sources import checked_source, chunk_revision
    from .index_status import doctor, list_errors, scan_history, status_index
    from .index_writer import (
        enable_formats,
        init_index,
        process_candidate,
        stale_file_count,
        structured_api,
        update_index,
    )
else:
    from index_arguments import (
        add_filters,
        add_json_flag,
        add_search_arguments,
        build_parser,
        format_human,
        parse_amount,
    )
    from index_cache import (
        CACHE_NAME,
        cache_prefix,
        get_full_text,
        matching_cache_path,
        prune_cache,
        safe_cached_path,
        verified_cache,
        write_cache,
    )
    from index_chunks import document_type, make_chunks, markdown_sections, split_text, structured_pieces, summarize
    from index_cli import main, run
    from index_config import (
        CONFIG_NAME,
        CONTRACT_VERSION,
        DB_NAME,
        DEFAULT_CONFIG,
        EMBEDDING_PIPELINE_VERSION,
        ENTITY_FIELDS,
        EXTRA_TYPES,
        PARSER_VERSION,
        SCHEMA_VERSION,
        STATE_DIR_NAME,
        VERSION,
        Candidate,
        Chunk,
        CommandParser,
        DocIndexError,
        ParsedBlock,
        ParsedDocument,
        ParserError,
        Progress,
        UnsupportedParser,
        atomic_write_text,
        embedding_fingerprint,
        error_payload,
        json_dump,
        load_config,
        package_version,
        path_key,
        pipeline_fingerprint,
        redirected_path,
        relative_posix,
        resolve_root,
        storage_keys,
        utc_now,
        validate_state,
    )
    from index_database import connect_db, create_database, ensure_current_schema, index_lock
    from index_embeddings import (
        CURRENT_EMBEDDING,
        EMBEDDING_SCOPE,
        embed_index,
        embedding_cache_folder,
        embedding_coverage,
        embedding_status,
        embedding_windows,
        encode_vectors,
        load_embedding_model,
    )
    from index_folders import (
        FolderUpdates,
        delete_file_chunks,
        insert_file_chunks,
        refresh_folder_branch,
        refresh_folder_record,
    )
    from index_metadata import (
        apply_folder_summary,
        apply_metadata,
        enrichment_payload,
        enrichment_pending,
        folder_payload,
        folder_pending,
        get_file,
        metadata_version,
        normalized_evidence_text,
        read_json_input,
        validate_metadata_payload,
    )
    from index_parsers import (
        W_NS,
        W,
        check_source_size,
        check_text_size,
        clean_cell,
        decode_text,
        docx_table,
        get_docling_converter,
        paragraph_heading_level,
        parse_csv,
        parse_document,
        parse_document_in_process,
        parse_docx,
        parse_pdf,
        parse_pdf_docling,
        parse_pdf_pypdf,
        parse_plain,
        parse_xls,
        parse_xlsx,
        remember_row,
        resolve_model_path,
        word_text,
        worker_request,
        xlsx_merges,
    )
    from index_parsing import ParseCache, parse_stable_document
    from index_scanner import excluded, file_system_id, hash_stable_file, is_reparse_or_link, scan_tree
    from index_search import (
        SearchFilters,
        amount_value,
        effective_metadata,
        entity_date,
        extension_key,
        fts_query,
        parse_day,
        query_terms,
        result_from_row,
        search_index,
        semantic_ranked_rows,
        snippet,
    )
    from index_sources import checked_source, chunk_revision
    from index_status import doctor, list_errors, scan_history, status_index
    from index_writer import (
        enable_formats,
        init_index,
        process_candidate,
        stale_file_count,
        structured_api,
        update_index,
    )


if __name__ == "__main__":
    if not __package__:
        sys.modules.setdefault("doc_index", sys.modules[__name__])
    raise SystemExit(main())
