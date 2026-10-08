"""Qt front end, split by panel.

``main.py`` used to hold every widget, every renderer and the whole IPC lifecycle in one 2000-line
module. It is now a thin entry point that re-exports the names other code imports, plus this
package:

===================  ==========================================================================
module               responsibility
===================  ==========================================================================
``constants``        role ids, search/sort modes, the tooltips and ``HEADLESS``
``theme``            palette, font and the single shared stylesheet
``panels``           ``CollectionTree``, the empty state and the mixins that build the three columns
``browse``           the tree, the browsing list and search
``preview``          the reading pane: rendering, outline, highlights
``seeds``            seed examples for a category
``analysis``         the analysis command, its facet/queue readouts and its zero-suggestion report
``suggestions``      the filing-suggestion dialog (high-confidence rows pre-checked)
``review``           the change-proposal dialog (the review gate's front end)
``help``             the in-app help dialog over ``knowledge_base.help``
``settings``         ``SettingsDialog`` and the model/backend lifecycle
``tasks``            heavy operations, cancellation and their completion reports
``treeview``         the 知识树 view: the library as headings / folders / analysis results
``window``           ``KnowledgeBaseWindow``: state, signal wiring, request lifecycle
===================  ==========================================================================

The split is by *panel*, and the pieces are mixins rather than free functions because they are all
about the same object: they read and write the window's state (``self.tree``, ``self._hits``,
``self._heavy_rid``) and the Qt signals in ``window`` connect to their bound methods directly. No
event bus, no framework - a handler is still just a method, it is only filed somewhere you can find
it.

Only ``constants`` is safe to import on its own: everything else expects a ``KnowledgeBaseWindow``
to exist. Nothing outside the package should import these modules - use ``knowledge_base.main``.
"""

from __future__ import annotations

__all__ = [
    "constants",
    "theme",
    "panels",
    "browse",
    "preview",
    "seeds",
    "analysis",
    "suggestions",
    "review",
    "help",
    "settings",
    "tasks",
    "treeview",
    "window",
]
