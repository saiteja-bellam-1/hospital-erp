import { useQuery } from '@tanstack/react-query';
import axios from 'axios';

/**
 * {enabled, connected} — WhatsApp buttons render only when the administrator has
 * switched the feature on AND the hospital's WhatsApp is linked.
 */
export default function useWhatsAppStatus() {
  const { data } = useQuery({
    queryKey: ['whatsapp-status'],
    queryFn: async () => (await axios.get('/api/whatsapp/status')).data,
    // Served from the backend's status cache; no need to refetch on every
    // tab focus across all the pages that show WhatsApp buttons.
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    retry: false,
  });
  return { enabled: !!data?.enabled, connected: !!data?.connected, available: !!(data?.enabled && data?.connected) };
}
