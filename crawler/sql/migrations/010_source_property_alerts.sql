-- Run once as postgres after 009. No inventory or delivery history is rewritten.
BEGIN;
SET LOCAL search_path=pg_catalog;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='30s';

-- One serialized Actions workflow at a time. Only the crawler can open the
-- window. A killed runner cannot leave yesterday's sources authorized.
CREATE TABLE crawler.alert_window (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    attempt text NOT NULL CHECK (attempt ~ '^[1-9][0-9]*:[1-9][0-9]*$'),
    receipts jsonb NOT NULL CHECK (jsonb_typeof(receipts)='object'),
    expires_at timestamptz NOT NULL
);
ALTER TABLE crawler.alert_window ENABLE ROW LEVEL SECURITY;
ALTER TABLE crawler.alert_window FORCE ROW LEVEL SECURITY;
REVOKE ALL ON crawler.alert_window FROM PUBLIC,anon,authenticated,authenticator,service_role,
    crawler_customer_reader,property_finder_web_reader,crawler_writer;
GRANT SELECT,INSERT,UPDATE ON crawler.alert_window TO crawler_writer;
CREATE POLICY alert_window_writer ON crawler.alert_window FOR ALL TO crawler_writer
    USING (true) WITH CHECK (expires_at <= clock_timestamp()+interval '15 minutes');

-- Both the Actions verifier and the final dispatch check use this definition.
-- checked_at on crawl_runs is the end of the write. Source checkpoints use
-- the earlier observation time, also stored in summary.source_observed_at.
CREATE FUNCTION crawler.verified_alert_sources(p_attempt text)
RETURNS TABLE(source_key text, snapshot_sha256 text, observed_at timestamptz)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog AS $$
    SELECT s.source_key,r.snapshot_sha256,s.last_complete_check_at
    FROM crawler.sources s JOIN crawler.crawl_runs r USING(source_key)
    WHERE s.enabled AND NOT s.synthetic
      AND s.source_key IN ('myoko_akiya_bank','joetsu_akiya_bank','shinano_akiya_bank',
                           'iizuna_akiya_bank','suumo','rakusumu')
      AND s.last_successful_check_at=s.last_complete_check_at
      AND r.status='complete' AND r.checked_at=r.finished_at
      AND r.summary->>'workflow_attempt'=p_attempt
      AND r.summary @> '{"input":"validated_html_index","absence_inference":true}'::jsonb
      AND r.snapshot_sha256 IS NOT NULL AND r.idempotency_key='json-sync:v1:'||r.snapshot_sha256
      AND r.records_extracted>0 AND r.records_processed>=r.records_extracted
      AND r.records_processed=(SELECT count(*) FROM crawler.properties p WHERE p.source_key=s.source_key)
      AND s.last_complete_check_at=CASE
          WHEN pg_input_is_valid(r.summary->>'source_observed_at','timestamptz')
          THEN (r.summary->>'source_observed_at')::timestamptz END
      AND s.last_complete_check_at<=r.started_at
      AND NOT EXISTS (SELECT FROM crawler.crawl_runs later WHERE later.source_key=s.source_key
                      AND later.id<>r.id AND later.started_at>=r.started_at)
$$;
REVOKE ALL ON FUNCTION crawler.verified_alert_sources(text) FROM PUBLIC,anon,authenticated,
    authenticator,service_role,crawler_customer_reader,property_finder_web_reader;
GRANT EXECUTE ON FUNCTION crawler.verified_alert_sources(text) TO crawler_writer;

-- The service's existing claim and pre-send dispatch both call this function.
-- Keep the restricted inventory projection and every opt-in/discovery check
-- from 009. The administrator's separate test path is unchanged.
CREATE OR REPLACE FUNCTION finder_security.alert_candidates(p_user uuid,p_test boolean) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog SET row_security=on AS $$
DECLARE result jsonb; BEGIN
 WITH fresh AS MATERIALIZED (
   SELECT v.source_key,v.observed_at,w.receipts->v.source_key->'reviewed' AS reviewed
   FROM crawler.alert_window w
   CROSS JOIN LATERAL crawler.verified_alert_sources(w.attempt) v
   WHERE w.expires_at>clock_timestamp()
     AND w.receipts->v.source_key->>'sha256'=v.snapshot_sha256
 )
 SELECT COALESCE(jsonb_agg(q.item ORDER BY q.discovered,q.listing),'[]') INTO result FROM (
 SELECT item,p.first_discovered_at AS discovered,p.id AS listing FROM finder_security.visible_inventory_rows(NULL,NULL) AS inventory(item)
 JOIN crawler.properties p ON p.id=(item->>'listing_id')::uuid
 LEFT JOIN finder_security.alert_preferences pref ON pref.user_id=p_user
 LEFT JOIN fresh f ON f.source_key=p.source_key
 WHERE finder_security.alert_area(item->>'municipality') IS NOT NULL
 AND (p_test OR (pref.enabled AND finder_security.alert_area(item->>'municipality')=ANY(pref.areas)
 AND p.last_seen_at=f.observed_at AND p.last_checked_at=f.observed_at
 AND p.listing_status='active' AND p.availability_status='active' AND NOT p.portal_duplicate_review_pending
 AND (p.source_key NOT IN ('suumo','rakusumu') OR (
      f.reviewed ? p.source_property_id
      AND EXISTS (SELECT FROM fresh bank WHERE bank.source_key=CASE p.municipality
          WHEN 'Myoko' THEN 'myoko_akiya_bank' WHEN 'Joetsu' THEN 'joetsu_akiya_bank'
          WHEN 'Shinano Town' THEN 'shinano_akiya_bank' END)
      AND (p.source_key='suumo' OR EXISTS (SELECT FROM fresh WHERE source_key='suumo'))))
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
COMMIT;
