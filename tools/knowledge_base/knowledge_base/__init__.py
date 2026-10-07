"""Standalone local knowledge base tool.

This package is an application, not a library, so nothing is imported here: ``import
knowledge_base.store`` must not drag in Qt or onnxruntime on its way past this file. What follows is
the map, so the next change knows which module owns what.

Public surface - safe to import from other code (``build_exe.py``, ``__main__.py``, tests, the
verification scripts under ``_bootstrap``)
=====================================================================================================
``knowledge_base.main``
    The Qt entry point. ``main()`` is what the executable runs, and the module re-exports the names
    the outside world uses (``KnowledgeBaseWindow``, ``ROLE_KIND``/``ROLE_ID``/``ROLE_TAG``/
    ``ROLE_INDEX``, ``HEADLESS``, ``asset_icon``, ``MODE_HELP``, ``SORT_MODES``) from the modules
    below. Import from here, never from ``knowledge_base.ui.*``.
``knowledge_base.cli``
    Headless command line (import/search/stats/selftest) - how to drive the tool without a GUI.
``knowledge_base.client``
    The UI-side handle on the backend process: ``BackendClient`` submits operations and re-emits the
    replies as Qt signals.
``knowledge_base.service``
    ``BackendService``: the object that owns the database and the embedder. Every operation it can
    answer is registered under ``knowledge_base.ops`` and reachable through
    ``BackendService.dispatch``; ``HEAVY_OPS``/``LIGHT_OPS`` say which ones block.
``knowledge_base.store`` / ``search`` / ``sync`` / ``chunker`` / ``textutil`` / ``render``
    Pure data layer: schema and queries, retrieval, incremental ingest, chunking, text helpers and
    Markdown rendering. No Qt, no model.
``knowledge_base.embed`` / ``model_store``
    Model catalogue, the local ONNX embedder, and downloading/deploying model files.

Internal - import only if you are changing them (each says why it exists)
=========================================================================
``knowledge_base.ops``
    The backend operations, split by domain, each registered with ``@op(...)``.
``knowledge_base.ui``
    The window, split by panel into mixins composed by ``ui.window``.
``knowledge_base.worker``
    The child process that serves operations; one heavy job at a time.
``knowledge_base.agent`` / ``analyze`` / ``proposals`` / ``diagnostics``
    Agent bridge (CLI and file inbox), rule-based extraction, the review gate for locked content, and
    the diagnostic log helper.
"""
