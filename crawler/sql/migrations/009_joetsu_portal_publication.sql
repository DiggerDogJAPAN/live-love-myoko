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
    IF to_regprocedure('public.finder_properties_page(uuid,integer)') IS NOT NULL THEN
        RAISE EXCEPTION 'Joetsu portal publication is already or partly installed';
    END IF;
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
            AND address ~ '^(〒?[0-9]{3}-[0-9]{4}[[:space:]]*)?(新潟県)?妙高市'
            AND (source_key='rakusumu' OR original_listing_url ~ '^https://suumo[.]jp/(chukoikkodate|ikkodate)/niigata/sc_myoko/'))
        OR (municipality='Shinano Town' AND source_key='suumo'
            AND address ~ '^(〒?[0-9]{3}-[0-9]{4}[[:space:]]*)?(長野県)?(上水内郡)?信濃町'
            AND original_listing_url ~ '^https://suumo[.]jp/(chukoikkodate|ikkodate)/nagano/sc_kamiminochigun/')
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

-- The existing browser still requests a single <=500-row snapshot. Preserve
-- that feed while an authenticated keyset API serves the expanded coverage.
GRANT crawler_customer_reader TO postgres WITH INHERIT FALSE, SET TRUE;
GRANT USAGE,CREATE ON SCHEMA finder_security TO crawler_customer_reader;
SET LOCAL ROLE crawler_customer_reader;
GRANT EXECUTE ON FUNCTION finder_security.saved_visible_properties(uuid[]) TO crawler_customer_reader;

CREATE OR REPLACE FUNCTION finder_security.saved_visible_properties(p_ids uuid[])
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog SET row_security=on AS $$
    SELECT COALESCE(jsonb_agg(to_jsonb(p)),'[]'::jsonb) FROM (
        SELECT listing_id,title,asking_price_jpy,location_en,location_display,location_ja,
            publication_status,availability_status,source_attribution,original_pdf_url,thumbnail_url,
            location_needs_review,region_en,region_ja,municipality,property_type,transaction_type,purchase_conditions_ja
        FROM property_api.customer_properties
        WHERE (p_ids IS NULL OR listing_id=ANY(p_ids)) AND publication_status='active' AND availability_status='active'
          AND (p_ids IS NOT NULL OR municipality<>'Joetsu' OR source_attribution NOT IN ('Source: SUUMO','Source: Rakusumu'))
        ORDER BY asking_price_jpy ASC NULLS LAST,original_pdf_url ASC
        LIMIT CASE WHEN p_ids IS NULL THEN 501 ELSE 20 END
    ) p
$$;

REVOKE ALL ON FUNCTION finder_security.saved_visible_properties(uuid[]) FROM PUBLIC,anon,authenticated,service_role,
    authenticator,crawler_writer,property_finder_web_reader,crawler_customer_reader;
GRANT EXECUTE ON FUNCTION finder_security.saved_visible_properties(uuid[]) TO postgres;

CREATE FUNCTION finder_security.visible_inventory_rows(p_after uuid,p_limit integer)
RETURNS SETOF jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog SET row_security=on AS $$
    SELECT to_jsonb(p) FROM (
        SELECT listing_id,title,asking_price_jpy,location_en,location_display,location_ja,
            publication_status,availability_status,source_attribution,original_pdf_url,thumbnail_url,
            location_needs_review,region_en,region_ja,municipality,property_type,transaction_type,purchase_conditions_ja
        FROM property_api.customer_properties
        WHERE (p_after IS NULL OR listing_id>p_after) AND publication_status='active' AND availability_status='active'
        ORDER BY listing_id LIMIT p_limit
    ) p
$$;
REVOKE ALL ON FUNCTION finder_security.visible_inventory_rows(uuid,integer) FROM PUBLIC,anon,authenticated,service_role,
    authenticator,crawler_writer,property_finder_web_reader,crawler_customer_reader;
GRANT EXECUTE ON FUNCTION finder_security.visible_inventory_rows(uuid,integer) TO postgres;
RESET ROLE;
REVOKE USAGE,CREATE ON SCHEMA finder_security FROM crawler_customer_reader;
REVOKE crawler_customer_reader FROM postgres GRANTED BY postgres;

CREATE FUNCTION public.finder_properties_page(p_after uuid DEFAULT NULL,p_limit integer DEFAULT 100)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog SET row_security=on AS $$
DECLARE rows jsonb; more boolean;
BEGIN
    IF (finder_security.api_account_snapshot()->>'finderAccess')::boolean IS NOT TRUE THEN
        RAISE EXCEPTION 'active_membership_required' USING ERRCODE='42501';
    END IF;
    IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 200 THEN
        RAISE EXCEPTION 'invalid_page' USING ERRCODE='22023';
    END IF;
    SELECT COALESCE(jsonb_agg(r.item ORDER BY r.ordinality) FILTER (WHERE r.ordinality<=p_limit),'[]'::jsonb),
           count(*)>p_limit INTO rows,more
    FROM finder_security.visible_inventory_rows(p_after,p_limit+1) WITH ORDINALITY AS r(item,ordinality);
    RETURN jsonb_build_object('rows',rows,'count',jsonb_array_length(rows),
        'nextCursor',CASE WHEN more THEN rows->(p_limit-1)->>'listing_id' END);
EXCEPTION WHEN OTHERS THEN
    IF SQLERRM IN ('authentication_required','account_unavailable','active_membership_required','invalid_page') THEN RAISE; END IF;
    RAISE LOG 'finder_rpc_failure operation=properties_page databaseCode=%',SQLSTATE;
    RAISE EXCEPTION 'directory_unavailable' USING ERRCODE='P0001';
END $$;
ALTER FUNCTION public.finder_properties_page(uuid,integer) OWNER TO postgres;
REVOKE ALL ON FUNCTION public.finder_properties_page(uuid,integer) FROM PUBLIC,anon,authenticated,service_role,
    authenticator,crawler_writer,crawler_customer_reader,property_finder_web_reader;
GRANT EXECUTE ON FUNCTION public.finder_properties_page(uuid,integer) TO authenticated;

CREATE OR REPLACE FUNCTION finder_security.alert_candidates(p_user uuid,p_test boolean) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog SET row_security=on AS $$
DECLARE result jsonb; BEGIN
 SELECT COALESCE(jsonb_agg(q.item ORDER BY q.discovered,q.listing),'[]') INTO result FROM (
 SELECT item,p.first_discovered_at AS discovered,p.id AS listing FROM finder_security.visible_inventory_rows(NULL,NULL) AS inventory(item)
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
-- Verify the non-bypass inventory before committing policy and API changes.
DO $$
BEGIN
    IF jsonb_array_length(finder_security.saved_visible_properties(NULL::uuid[]))>500 THEN
        RAISE EXCEPTION 'Existing Finder snapshot exceeds its deployed limit';
    END IF;
    IF (SELECT count(DISTINCT item->>'source_attribution')
        FROM finder_security.visible_inventory_rows(NULL,NULL) AS inventory(item)
        WHERE item->>'municipality'='Joetsu'
          AND item->>'source_attribution' IN ('Source: SUUMO','Source: Rakusumu'))<>2 THEN
        RAISE EXCEPTION 'Both refreshed Joetsu portal sources must pass the customer reader policy';
    END IF;
END $$;
NOTIFY pgrst, 'reload schema';
COMMIT;
