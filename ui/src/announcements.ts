/**
 * Announcement configuration for the announcement/news modal system.
 */
export interface Announcement {
  id: string;
  title: string;
  content: string; // Markdown supported
  effect?: 'fireworks' | 'none';
  requiresPending?: boolean;
  date: string;
  effectiveFrom: string; // ISO date string, e.g. "2026-04-07"
  effectiveTo?: string;  // ISO date string, optional. If blank, no end date.
}

export const ANNOUNCEMENTS: Announcement[] = [
  {
    id: 'version_2_3_0',
    title: 'SightSinger 2.3.0 Update',
    content: '- **PDF upload is now supported**: AI turns a PDF exported from music notation software into MusicXML, ready to be sung.\n\n- **Credit Packs**: now available for every plan, up to 5 at a time.\n\n**Also new in 2.x**: Reverb, Download zip, Sing All, My Songs and song sharing.',
    effect: 'none',
    // Temporary, so nobody sees it: set both to the day PDF import opens to everyone.
    date: '2099-01-01',
    effectiveFrom: '2099-01-01',
  },
  {
    id: 'version_2_2_0',
    title: 'SightSinger 2.2.0 Update',
    content: '- Added **Reverb** settings under the Tracks list.\n\n**New in 2.1.0**: Download zip collects the latest take of each part.\n\n**New in 2.0.0**: Sing All, My Songs and song sharing.',
    effect: 'none',
    date: '2026-12-24',
    effectiveFrom: '2026-12-24',
  },
  {
    id: 'version_2_1_0',
    title: 'SightSinger 2.1.0 Update',
    content: '- **Download zip** now collects the latest take of each part and only charges credits when you download.\n\n**New in 2.0.0**: Sing All, My Songs and song sharing.',
    effect: 'none',
    date: '2026-12-10',
    effectiveFrom: '2026-12-10',
  },
  {
    id: 'version_2_0_0',
    title: 'SightSinger 2.0.0 Update',
    content: '- **Sing All**: every part sung in one click, mixes in one zip.\n\n- **My Songs**: all your scores and takes are saved in one place.\n\n- **Share a song**: one link to listen and follow the score.',
    effect: 'none',
    date: '2026-11-27',
    effectiveFrom: '2026-11-27',
  },
  {
    id: 'version_1_2_1',
    title: 'SightSinger 1.2.1 Update',
    content: 'The LIEE voicebank is temporarily unavailable while we clarify its licence. We’ll restore the service as soon as possible. Thank you for your patience.',
    effect: 'none',
    date: '2026-11-12',
    effectiveFrom: '2026-11-12',
  },
  {
    id: 'version_1_2_0',
    title: 'SightSinger 1.2.0 Update',
    content: '- Much faster part splitting: about 2x faster for simple scores, and up to 5x faster for large scores with several parts.\n\n- More reliable on large, complex scores: far fewer timeouts.\n\n- More accurate part splitting for parts that take turns on one staff and parts written in chords.\n\n- Bug fixes and stability improvements.',
    effect: 'none',
    date: '2026-11-09',
    effectiveFrom: '2026-11-09',
  },
  {
    id: 'version_1_1_0',
    title: 'SightSinger 1.1.0 Update',
    content: '- Play vocal and instrument tracks together.\n\n- Support for repeat notations: repeat signs, 1st / 2nd endings, D.C., D.S. and more.\n\n- Download the full mix of vocals and instruments: what you hear is what you get.\n\n- Fewer AI hallucinations and improved stability.',
    effect: 'none',
    date: '2026-10-05',
    effectiveFrom: '2026-10-05',
  },
  {
    id: 'version_1_0_2',
    title: 'SightSinger 1.0.2 Update',
    content: '- Added solfege support: SightSinger can now add and sing solfege lyrics.\n\n- Supports both movable-do and fixed-do solfege.\n\n- Solfege can be used to sing scores when the original lyric language is not supported yet.\n\n- Added Download score and Print score buttons to the Studio score preview.\n\n- Added a Page / Horizontal layout toggle for the Studio score preview.',
    effect: 'none',
    date: '2026-06-29',
    effectiveFrom: '2026-06-29',
    effectiveTo: '2026-07-06',
  },
  {
    id: 'trial_reset_v1',
    title: 'Trial Reset & Extension!',
    content: 'We\'ve updated our free trial policy! Your account has been reset to **20 credits** (10 minutes of audio) and your expiry has been extended to **30 days**. Enjoy the new Singer!',
    effect: 'fireworks',
    requiresPending: true,
    date: '2026-04-07',
    effectiveFrom: '2026-04-07',
  }
];

export const LATEST_ANNOUNCEMENT_ID = ANNOUNCEMENTS[0].id;
