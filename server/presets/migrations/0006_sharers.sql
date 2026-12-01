-- Blocking a sharer (2026-12-02, the README's "Rules for sharing"). The app sends a random ID it makes once and keeps in
-- the sim's stored data (through the mod's updates and reinstalls, as the shares' edit keys); the server keeps only a
-- keyed hash of it (HMAC with SALT), with each preset shared or updated from it. The admin can block that hash: shares
-- and updates from it are refused. Presets from apps without the ID (0.8.0 and older) have none: they can't be
-- blocked.

ALTER TABLE presets ADD COLUMN sharer TEXT NOT NULL DEFAULT '';
CREATE INDEX presets_sharer ON presets (sharer);

CREATE TABLE blocked (
  sharer TEXT PRIMARY KEY,                  -- the install ID's keyed hash
  created INTEGER NOT NULL,                 -- unix ms
  preset_id TEXT NOT NULL DEFAULT ''        -- the preset it was blocked for
);
