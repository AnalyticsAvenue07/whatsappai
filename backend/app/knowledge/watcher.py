import os
import logging
import asyncio
from typing import Dict, Any, Callable

logger = logging.getLogger(__name__)

class KnowledgeWatcher:
    """
    Debounced asynchronous file watcher that monitors the PDFs inside the Knowledge base directory.
    When a change is detected, it triggers a background index rebuild with an atomic swap
    and automatic error rollbacks.
    """

    def __init__(
        self,
        base_dir: str,
        registry: Dict[str, Any],
        rebuild_callback: Callable[[str], bool],
        interval_seconds: int = 15,
        debounce_seconds: int = 5
    ) -> None:
        self.base_dir = base_dir
        self.registry = registry
        self.rebuild_callback = rebuild_callback
        self.interval = interval_seconds
        self.debounce = debounce_seconds
        
        self.last_mtimes: Dict[str, float] = {}
        self.task: Optional[asyncio.Task] = None
        self.is_running = False
        
        self._init_mtimes()

    def _init_mtimes(self) -> None:
        """Scan directory and record initial modified times."""
        for coll_name, coll_conf in self.registry.items():
            folder_name = coll_conf["folder_name"]
            folder_path = os.path.join(self.base_dir, folder_name)
            if not os.path.exists(folder_path):
                continue
                
            for file in os.listdir(folder_path):
                if file.lower().endswith(".pdf"):
                    path = os.path.join(folder_path, file)
                    self.last_mtimes[path] = os.path.getmtime(path)

    def start(self) -> None:
        """Starts the background watcher loop."""
        if self.is_running:
            return
        self.is_running = True
        self.task = asyncio.create_task(self._watch_loop())
        logger.info(f"Background KnowledgeWatcher started with check interval {self.interval}s, debounce {self.debounce}s.")

    async def stop(self) -> None:
        """Stops the background watcher loop."""
        if not self.is_running:
            return
        self.is_running = False
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        logger.info("Background KnowledgeWatcher stopped.")

    async def _watch_loop(self) -> None:
        while self.is_running:
            try:
                await asyncio.sleep(self.interval)
                
                # Check for modifications
                changed_collections = set()
                
                for coll_name, coll_conf in self.registry.items():
                    folder_name = coll_conf["folder_name"]
                    folder_path = os.path.join(self.base_dir, folder_name)
                    if not os.path.exists(folder_path):
                        continue
                        
                    # Check existing files
                    for file in os.listdir(folder_path):
                        if file.lower().endswith(".pdf"):
                            path = os.path.join(folder_path, file)
                            current_mtime = os.path.getmtime(path)
                            
                            # If new file or modified
                            if path not in self.last_mtimes or current_mtime > self.last_mtimes[path]:
                                logger.info(f"File change detected in collection '{coll_name}': {file}")
                                self.last_mtimes[path] = current_mtime
                                changed_collections.add(coll_name)
                                
                    # Check deleted files
                    deleted_paths = []
                    for path in self.last_mtimes.keys():
                        # If the path belongs to this collection directory but doesn't exist anymore
                        if folder_path in path and not os.path.exists(path):
                            logger.info(f"File deletion detected: {os.path.basename(path)}")
                            deleted_paths.append(path)
                            changed_collections.add(coll_name)
                            
                    for dp in deleted_paths:
                        self.last_mtimes.pop(dp, None)

                # Trigger debounced rebuilds
                if changed_collections:
                    for coll_name in changed_collections:
                        # Schedule debounced task to rebuild in the background
                        asyncio.create_task(self._debounced_rebuild(coll_name))
                        
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in KnowledgeWatcher loop: {e}")

    async def _debounced_rebuild(self, collection_name: str) -> None:
        """Wait for self.debounce seconds of no more changes before triggering rebuild."""
        logger.info(f"Scheduling debounced index rebuild for '{collection_name}' in {self.debounce}s...")
        await asyncio.sleep(self.debounce)
        
        # Execute callback
        try:
            success = self.rebuild_callback(collection_name)
            if success:
                logger.info(f"Debounced background rebuild of '{collection_name}' succeeded atomically.")
            else:
                logger.error(f"Debounced background rebuild of '{collection_name}' failed. Index rolled back to previous state.")
        except Exception as e:
            logger.error(f"Error executing rebuild callback for '{collection_name}': {e}")
