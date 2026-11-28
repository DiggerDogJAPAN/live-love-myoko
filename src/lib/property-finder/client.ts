import { supabaseRpc } from '../auth/supabase';
import { customerProperty, type CustomerViewRow } from './property-data';
import type { FinderProperty } from './model';

const pageSize = 100;
const listingId = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

export async function fetchFinderProperties(signal?: AbortSignal): Promise<FinderProperty[]> {
    const properties: FinderProperty[] = [];
    let after: string | null = null;
    for (;;) {
        signal?.throwIfAborted();
        const page = await supabaseRpc('finder_properties_page', { p_after: after, p_limit: pageSize }, signal);
        try {
            if (!Array.isArray(page.rows) || page.rows.length > pageSize || page.count !== page.rows.length)
                throw new Error();
            // The RPC orders every page by UUID. Strict progress also excludes duplicate rows.
            for (const row of page.rows as CustomerViewRow[]) {
                const id = row.listing_id;
                if (typeof id !== 'string' || !listingId.test(id) || (after !== null && id <= after)) throw new Error();
                after = id;
                const property = customerProperty(row);
                if (property) properties.push(property);
            }
            if (page.nextCursor === null) return properties;
            if (page.count !== pageSize || page.nextCursor !== after) throw new Error();
        } catch {
            throw new Error('directory_unavailable');
        }
    }
}
