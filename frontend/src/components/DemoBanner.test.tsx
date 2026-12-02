import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/api';
import { DemoBanner } from './DemoBanner';

vi.mock('../api/api', () => ({ api: { config: vi.fn() } }));
const mocked = vi.mocked(api);

function renderBanner() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <DemoBanner />
    </QueryClientProvider>,
  );
}

beforeEach(() => vi.clearAllMocks());

describe('DemoBanner', () => {
  it('states the limits, retention and the no-sensitive-data warning in demo mode', async () => {
    mocked.config.mockResolvedValue({
      demo_mode: true,
      max_upload_mb: 5,
      demo_daily_extractions_per_user: 10,
      demo_daily_extractions_total: 200,
      demo_retention_hours: 24,
    });
    renderBanner();
    const note = await screen.findByRole('note', { name: 'Demo notice' });
    expect(note).toHaveTextContent('Do not upload personal or sensitive documents');
    expect(note).toHaveTextContent('deleted after 24 hours');
    expect(note).toHaveTextContent('10 extractions per user per day, 200 in total per day, files up to 5 MB');
  });

  it('renders nothing outside demo mode', async () => {
    mocked.config.mockResolvedValue({
      demo_mode: false,
      max_upload_mb: 50,
      demo_daily_extractions_per_user: null,
      demo_daily_extractions_total: null,
      demo_retention_hours: null,
    });
    renderBanner();
    await vi.waitFor(() => expect(mocked.config).toHaveBeenCalled());
    expect(screen.queryByRole('note')).toBeNull();
  });
});
