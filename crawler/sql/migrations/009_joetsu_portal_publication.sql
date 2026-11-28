-- Apply after successful fresh Joetsu acquisitions for both approved portals.
BEGIN;
SET LOCAL search_path=pg_catalog;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='60s';

-- Lock out routine acquisition and take a stable view of listing eligibility.
SELECT pg_advisory_xact_lock(hashtext('property-daily:suumo'));
SELECT pg_advisory_xact_lock(hashtext('property-daily:rakusumu'));
LOCK TABLE crawler.properties IN SHARE ROW EXCLUSIVE MODE;

DO $$
BEGIN
    IF (SELECT count(*) FROM crawler.sources s
        WHERE s.source_key IN ('suumo','rakusumu') AND s.enabled AND NOT s.synthetic
          AND s.permissions @> '{"factual_collection":true,"commercial_display":true}'::jsonb
          AND s.last_complete_check_at=s.last_successful_check_at
          AND s.last_complete_check_at>=transaction_timestamp()-interval '24 hours'
          AND EXISTS (SELECT 1 FROM crawler.crawl_runs r
                      WHERE r.source_key=s.source_key AND r.status='complete'
                        AND r.summary->>'input'='validated_html_index'
                        AND (r.summary->>'source_observed_at')::timestamptz=s.last_complete_check_at)
          AND EXISTS (SELECT 1 FROM crawler.properties p
                      WHERE p.source_key=s.source_key AND p.municipality='Joetsu'
                        AND p.source_facts->>'portal_scope_version'='2026-11-28-joetsu'
                        AND p.last_seen_at=s.last_complete_check_at))<>2 THEN
        RAISE EXCEPTION 'Both Joetsu portal feeds must complete a fresh verified crawl before publication';
    END IF;
END $$;

ALTER POLICY portal_duplicate_review_gate ON crawler.properties USING (
    NOT portal_duplicate_review_pending AND (
        source_key NOT IN ('suumo','rakusumu')
        OR (municipality='Myoko'
            AND address ~ '^(〒?[0-9]{3}-[0-9]{4}[[:space:]]*)?(新潟県)?妙高市')
        OR (municipality='Shinano Town'
            AND address ~ '^(〒?[0-9]{3}-[0-9]{4}[[:space:]]*)?(長野県)?(上水内郡)?信濃町')
        OR (municipality='Joetsu'
            AND address ~ '^(〒?[0-9]{3}-[0-9]{4}[[:space:]]*)?(新潟県)?上越市'
            AND (source_key='rakusumu' OR original_listing_url ~ '^https://suumo[.]jp/(chukoikkodate|ikkodate)/niigata/sc_joetsu/')
            AND source_facts->>'portal_scope_version'='2026-11-28-joetsu'
            AND last_seen_at=last_checked_at)
    )
);

-- Preserve discovery dates and establish a separate alert baseline for this
-- activation cohort. Other sources, areas, preferences and deliveries are untouched.
UPDATE crawler.sources
SET crawl_config=crawl_config || jsonb_build_object(
    'municipalities', CASE WHEN source_key='suumo' THEN ARRAY['Myoko','Joetsu','Shinano Town']
                           ELSE ARRAY['Myoko','Joetsu'] END,
    'scope_version','2026-11-28-joetsu',
    'joetsu_alerts_since', COALESCE(crawl_config->'joetsu_alerts_since', to_jsonb(statement_timestamp())))
WHERE source_key IN ('suumo','rakusumu');

CREATE OR REPLACE FUNCTION finder_security.alert_candidates(p_user uuid,p_test boolean) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog SET row_security=on AS $$
DECLARE props jsonb; result jsonb; BEGIN
 props:=finder_security.saved_visible_properties(NULL);
 IF jsonb_array_length(props)>500 THEN RAISE EXCEPTION 'alerts_inventory_limit'; END IF;
 SELECT COALESCE(jsonb_agg(q.item ORDER BY q.discovered,q.listing),'[]') INTO result FROM (
 SELECT item,p.first_discovered_at AS discovered,p.id AS listing FROM jsonb_array_elements(props) item
 JOIN crawler.properties p ON p.id=(item->>'listing_id')::uuid
 LEFT JOIN finder_security.alert_preferences pref ON pref.user_id=p_user
 WHERE finder_security.alert_area(item->>'municipality') IS NOT NULL
 AND (p_test OR (pref.enabled AND finder_security.alert_area(item->>'municipality')=ANY(pref.areas)
 AND (p.source_key NOT IN ('suumo','rakusumu') OR p.municipality<>'Joetsu'
      OR p.first_discovered_at>(SELECT (s.crawl_config->>'joetsu_alerts_since')::timestamptz
                               FROM crawler.sources s WHERE s.source_key=p.source_key))
 AND p.first_discovered_at>COALESCE((pref.area_since->>finder_security.alert_area(item->>'municipality'))::timestamptz,pref.enabled_since) AND p.first_discovered_at<=clock_timestamp()
 AND NOT EXISTS(SELECT 1 FROM finder_security.alert_notified n WHERE n.user_id=p_user AND n.listing_id=p.id)))
 AND item->>'original_pdf_url' ~ '^https://(www\.city\.myoko\.niigata\.jp|shinanomachi-iju\.jp|joetsu-akiyabank\.jp|www\.town\.iizuna\.nagano\.jp|rakuen-akiya\.jp|suumo\.jp|www\.rakusumu\.com)/[^[:space:]<>]+$'
 ORDER BY p.first_discovered_at,p.id LIMIT CASE WHEN p_test THEN 5 ELSE 500 END
 ) q;
 RETURN result;
END $$;
-- The deployed Finder RPC and client fail closed above 500 rows. Test the
-- real reader projection inside the same transaction so overflow cannot go live.
DO $$
DECLARE projected jsonb := finder_security.saved_visible_properties(NULL::uuid[]);
BEGIN
    IF jsonb_array_length(projected)>500 THEN
        RAISE EXCEPTION 'Publishing Joetsu portals would exceed the deployed 500-listing Finder limit';
    END IF;
    IF (SELECT count(DISTINCT item->>'source_attribution') FROM jsonb_array_elements(projected) item
        WHERE item->>'municipality'='Joetsu'
          AND item->>'source_attribution' IN ('Source: SUUMO','Source: Rakusumu'))<>2 THEN
        RAISE EXCEPTION 'Both refreshed Joetsu portal sources must pass the customer reader policy';
    END IF;
END $$;
COMMIT;
