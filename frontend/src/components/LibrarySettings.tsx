import { type FormEvent, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  api,
  HttpError,
  type Library,
  type LibraryFolder,
  type LibraryKind,
  LocalCopiesError,
} from "../api";
import { FolderPicker } from "./FolderPicker";

const KINDS: LibraryKind[] = ["anime", "movie", "series"];
const fieldClass = "mt-1 w-full rounded-md bg-neutral-950 px-3 py-1.5 text-sm ring-1 ring-white/10";

interface Props {
  library: Library;
  onClose: () => void;
  onSaved: () => void;
  onDeleted: () => void;
  // A folder was added or removed: the library's content changes, so the page reloads it.
  onFoldersChanged: () => void;
}

interface PendingRemoval {
  folder: LibraryFolder;
  count: number;
}

function StatusDot({ available }: { available: boolean }): JSX.Element {
  const { t } = useTranslation();
  return (
    <span
      title={t(available ? "librarySettings.folderOnline" : "librarySettings.folderOffline")}
      className={`inline-block h-2 w-2 shrink-0 rounded-full ${
        available ? "bg-emerald-400" : "bg-red-500"
      }`}
    />
  );
}

export function LibrarySettings({
  library,
  onClose,
  onSaved,
  onDeleted,
  onFoldersChanged,
}: Props): JSX.Element {
  const { t } = useTranslation();
  // The folder list follows the page's library, which is re-fetched periodically, so a
  // disk coming back turns its dot green while the dialog is open. The answer of an
  // add/remove shows at once and holds only until the next fresh copy arrives.
  const [justChanged, setJustChanged] = useState<Library | null>(null);
  const [seenLibrary, setSeenLibrary] = useState(library);
  if (seenLibrary !== library) {
    setSeenLibrary(library);
    setJustChanged(null);
  }
  const current = justChanged ?? library;
  const [name, setName] = useState(library.name);
  const [kind, setKind] = useState<LibraryKind>(library.kind);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [picking, setPicking] = useState(false);
  const [pendingRemoval, setPendingRemoval] = useState<PendingRemoval | null>(null);
  const [error, setError] = useState<string | null>(null);

  const fail = (reason: unknown): void => setError(String(reason));

  const save = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    api.updateLibrary(library.id, { name: name.trim(), kind }).then(onSaved).catch(fail);
  };

  const changed = (updated: Library): void => {
    setJustChanged(updated);
    setError(null);
    onFoldersChanged();
  };

  const addFolder = async (path: string): Promise<void> => {
    try {
      changed(await api.addLibraryFolder(library.id, path));
      setPicking(false);
    } catch (reason) {
      // Shown inside the picker, so the folder can be changed right there.
      if (reason instanceof HttpError && reason.status === 409) {
        throw new Error(t("librarySettings.folderConflict"));
      }
      if (reason instanceof HttpError && reason.status === 400) {
        throw new Error(t("librarySettings.folderInvalid"));
      }
      throw reason;
    }
  };

  const removeFolder = (folder: LibraryFolder, confirmLocalCopies: boolean): void => {
    api
      .removeLibraryFolder(library.id, folder.id, confirmLocalCopies)
      .then((updated) => {
        setPendingRemoval(null);
        changed(updated);
      })
      .catch((reason: unknown) => {
        if (reason instanceof LocalCopiesError) {
          setPendingRemoval({ folder, count: reason.count });
          return;
        }
        fail(reason);
      });
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      onClick={onClose}
    >
      <div
        className="w-full max-w-md rounded-xl bg-[#120e1d] ring-1 ring-white/10"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-white/10 px-5 py-3">
          <h2 className="font-semibold">{t("librarySettings.title")}</h2>
          <button onClick={onClose} className="text-neutral-400 hover:text-white">
            ✕
          </button>
        </div>

        <form onSubmit={save} className="space-y-3 px-5 py-4">
          <label className="block text-sm">
            <span className="text-neutral-400">{t("librarySettings.name")}</span>
            <input
              className={fieldClass}
              value={name}
              onChange={(event) => setName(event.target.value)}
              required
            />
          </label>
          <label className="block text-sm">
            <span className="text-neutral-400">{t("librarySettings.type")}</span>
            <select
              className={fieldClass}
              value={kind}
              onChange={(event) => setKind(event.target.value as LibraryKind)}
            >
              {KINDS.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </select>
          </label>

          <div className="text-sm">
            <span className="text-neutral-400">{t("librarySettings.folders")}</span>
            <ul className="mt-1 divide-y divide-white/5 rounded-md bg-neutral-950/50 ring-1 ring-white/10">
              <li className="flex items-center gap-2 px-3 py-1.5">
                <StatusDot available={current.primary_available} />
                <code className="min-w-0 flex-1 truncate text-xs" title={current.path}>
                  {current.path}
                </code>
                <span className="shrink-0 text-xs text-neutral-500">
                  {t("librarySettings.primaryFolder")}
                </span>
              </li>
              {current.extra_folders.map((folder) => (
                <li key={folder.id} className="flex items-center gap-2 px-3 py-1.5">
                  <StatusDot available={folder.available} />
                  <code className="min-w-0 flex-1 truncate text-xs" title={folder.path}>
                    {folder.path}
                  </code>
                  <button
                    type="button"
                    onClick={() => removeFolder(folder, false)}
                    title={t("librarySettings.removeFolder")}
                    aria-label={t("librarySettings.removeFolder")}
                    className="shrink-0 text-neutral-500 hover:text-red-400"
                  >
                    ✕
                  </button>
                </li>
              ))}
            </ul>
            {pendingRemoval !== null && (
              <div className="mt-2 space-y-2 rounded-md bg-red-500/10 p-3 text-xs ring-1 ring-red-500/30">
                <p>{t("librarySettings.localCopies", { count: pendingRemoval.count })}</p>
                <div className="flex justify-end gap-2">
                  <button
                    type="button"
                    onClick={() => setPendingRemoval(null)}
                    className="rounded-md px-2 py-1 ring-1 ring-white/10 hover:bg-white/10"
                  >
                    {t("librarySettings.cancel")}
                  </button>
                  <button
                    type="button"
                    onClick={() => removeFolder(pendingRemoval.folder, true)}
                    className="rounded-md bg-red-600 px-2 py-1 font-medium hover:bg-red-500"
                  >
                    {t("librarySettings.removeAnyway")}
                  </button>
                </div>
              </div>
            )}
            <div className="mt-2 flex items-start justify-between gap-3">
              <p className="text-xs text-neutral-500">{t("librarySettings.folderNote")}</p>
              <button
                type="button"
                onClick={() => setPicking(true)}
                className="shrink-0 rounded-md px-2 py-1 text-xs ring-1 ring-white/10 hover:bg-white/10"
              >
                + {t("librarySettings.addFolder")}
              </button>
            </div>
          </div>
          {error !== null && <p className="text-sm text-red-400">{error}</p>}

          <div className="flex items-center justify-between pt-2">
            {confirmDelete ? (
              <button
                type="button"
                onClick={() => api.deleteLibrary(library.id).then(onDeleted).catch(fail)}
                className="rounded-md bg-red-600 px-3 py-1.5 text-sm font-medium hover:bg-red-500"
              >
                {t("librarySettings.confirmDelete")}
              </button>
            ) : (
              <button
                type="button"
                onClick={() => setConfirmDelete(true)}
                className="rounded-md px-3 py-1.5 text-sm text-red-400 ring-1 ring-red-500/30 hover:bg-red-500/10"
              >
                {t("librarySettings.delete")}
              </button>
            )}
            <button
              type="submit"
              className="rounded-lg bg-gradient-to-r from-violet-600 to-fuchsia-600 px-3 py-1.5 text-sm font-medium text-white transition hover:from-violet-500 hover:to-fuchsia-500"
            >
              {t("librarySettings.save")}
            </button>
          </div>
        </form>
        {/* Inside the dialog, so a click on the picker's backdrop stops here and closes
            only the picker, not these settings too. */}
        {picking && <FolderPicker onClose={() => setPicking(false)} onPick={addFolder} />}
      </div>
    </div>
  );
}
