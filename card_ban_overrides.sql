BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS card_ban_overrides (
    card_name TEXT PRIMARY KEY COLLATE NOCASE,
    banned INTEGER NOT NULL CHECK (banned IN (0, 1)),
    source_url TEXT NOT NULL
);

INSERT INTO card_ban_overrides (card_name, banned, source_url)
VALUES ('Daze', 0, 'https://www.3cardblind.com/format-info/banlist')
ON CONFLICT (card_name) DO NOTHING;

DROP VIEW IF EXISTS cards;
CREATE VIEW cards AS
SELECT DISTINCT
    g."Card ID" AS card_id,
    g."Card Name" AS card_name,
    g."Image" AS image_url,
    g."Scryfall" AS scryfall_url,
    coalesce(o.banned, g."Banned") AS banned
FROM games_extract AS g
LEFT JOIN card_ban_overrides AS o ON o.card_name = g."Card Name"
WHERE g."Card ID" IS NOT NULL;

COMMIT;
