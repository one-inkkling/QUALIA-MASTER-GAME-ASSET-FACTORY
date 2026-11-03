// The Concept Forge sidebar: reusable tag bank with drag-and-drop tagging and
// global aliasing (renaming a key updates every connected asset).
import { useMemo, useState } from 'react';
import { useStore } from '../store/store';
import { TAG_GROUPS, type Tag, type TagGroup } from '../types';
import { TAG_MIME } from './common';

function TagRow({ tag, usage }: { tag: Tag; usage: number }) {
  const renameTag = useStore((s) => s.renameTag);
  const deleteTag = useStore((s) => s.deleteTag);
  const selectedId = useStore((s) => s.selectedId);
  const addTagToAsset = useStore((s) => s.addTagToAsset);
  const removeTagFromAsset = useStore((s) => s.removeTagFromAsset);
  const onSelected = useStore((s) => (s.selectedId ? s.assets.find((a) => a.id === s.selectedId)?.tags.includes(tag.uid) ?? false : false));
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(tag.key);
  return (
    <div
      className={`forge-tag ${onSelected ? 'on' : ''}`}
      draggable={!editing}
      onDragStart={(e) => {
        e.dataTransfer.setData(TAG_MIME, tag.uid);
        e.dataTransfer.setData('text/plain', tag.key);
        e.dataTransfer.effectAllowed = 'copy';
      }}
      title={`${tag.description}${tag.aliases.length ? `\nAliases: ${tag.aliases.join(', ')}` : ''}\nDrag onto an asset · double-click to rename (global alias) · click to toggle on selected asset`}
      style={{ borderLeftColor: tag.color }}
      onClick={() => {
        if (!selectedId || editing) return;
        if (onSelected) removeTagFromAsset(selectedId, tag.uid);
        else addTagToAsset(selectedId, tag.uid);
      }}
      onDoubleClick={(e) => {
        e.stopPropagation();
        setDraft(tag.key);
        setEditing(true);
      }}
    >
      {editing ? (
        <input
          className="input xs grow"
          autoFocus
          value={draft}
          onClick={(e) => e.stopPropagation()}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              renameTag(tag.uid, draft);
              setEditing(false);
            }
            if (e.key === 'Escape') setEditing(false);
          }}
          onBlur={() => setEditing(false)}
        />
      ) : (
        <>
          <span className="grip">⠿</span>
          <span className="tag-key">{tag.key}</span>
          {tag.aliases.length > 0 && <span className="alias" title={tag.aliases.join(', ')}>⟲{tag.aliases.length}</span>}
          <span className="usage">{usage}</span>
          <button
            className="chip-x"
            onClick={(e) => {
              e.stopPropagation();
              if (confirm(`Delete tag ${tag.key}? It will be removed from ${usage} asset(s).`)) deleteTag(tag.uid);
            }}
          >
            ×
          </button>
        </>
      )}
    </div>
  );
}

export function ConceptForge() {
  const tags = useStore((s) => s.tags);
  const assets = useStore((s) => s.assets);
  const addTag = useStore((s) => s.addTag);
  const selectedId = useStore((s) => s.selectedId);
  const [open, setOpen] = useState<Record<string, boolean>>({ Mechanical_Hooks: true, Materials: true, Factions: true, Loot_Tables: true, Destruction: true });
  const [newKey, setNewKey] = useState('');
  const [newGroup, setNewGroup] = useState<TagGroup>('Mechanical_Hooks');
  const [q, setQ] = useState('');
  const usage = useMemo(() => {
    const m = new Map<string, number>();
    for (const a of assets) for (const t of a.tags) m.set(t, (m.get(t) ?? 0) + 1);
    return m;
  }, [assets]);
  return (
    <aside className="concept-forge">
      <header>
        <h3>Concept Forge</h3>
        <div className="muted tiny">Drag tags onto assets / graph nodes. Double-click = rename everywhere. {selectedId ? `Click = toggle on ${selectedId}` : ''}</div>
      </header>
      <input className="input sm" placeholder="Filter tags…" value={q} onChange={(e) => setQ(e.target.value)} />
      <div className="forge-groups">
        {TAG_GROUPS.map((g) => {
          const list = tags.filter((t) => t.group === g && (!q || t.key.includes(q.toLowerCase())));
          return (
            <div key={g} className="forge-group">
              <button className="group-head" onClick={() => setOpen((o) => ({ ...o, [g]: !o[g] }))}>
                {open[g] || q ? '▾' : '▸'} {g.replace('_', ' ')} <span className="muted">{list.length}</span>
              </button>
              {(open[g] || q) && list.map((t) => <TagRow key={t.uid} tag={t} usage={usage.get(t.uid) ?? 0} />)}
            </div>
          );
        })}
      </div>
      <div className="forge-add">
        <input className="input sm" placeholder="new_tag_key" value={newKey} onChange={(e) => setNewKey(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter' && newKey.trim()) { addTag(newKey, newGroup); setNewKey(''); } }} />
        <select className="input sm" value={newGroup} onChange={(e) => setNewGroup(e.target.value as TagGroup)}>
          {TAG_GROUPS.map((g) => <option key={g}>{g}</option>)}
        </select>
        <button className="btn sm" disabled={!newKey.trim()} onClick={() => { addTag(newKey, newGroup); setNewKey(''); }}>
          + Add
        </button>
      </div>
    </aside>
  );
}
