## upload_score
To load another song, click "Add a score" (the + button by the chat box), then choose "Add a score…" at
the top of the menu. Two kinds of file work:
- MusicXML (.musicxml, .xml or compressed .mxl): free to add, and ready to sing at once.
- PDF of sheet music: converted into a score first, which costs credits. It must be a PDF exported from
  a notation program; scans and photos can't be read.
Image, MIDI and audio files don't work. A notation program's own file (such as .mscz) doesn't either:
export it as MusicXML or PDF first.

## pdf_to_score
A PDF of sheet music can be turned into a score to sing. It must be saved from a notation program: scans
and photos can't be read. The limit is 20 MB and 40 pages, with no password. Add the PDF with
"Add a score". Its pages open in the score panel, all ticked: untick the ones to leave out, or click a
page to see it larger. Circles mark the "Bars in doubt", where the first reading wasn't sure; point at
one to see why. There is nothing to fix by hand: the AI checks every bar against the page. The
"PDF to score" card in the chat shows the song title, the time and the credit total, which follows the
ticked pages: {pdf_base_credits}, plus 1 for every {pdf_bars_per_credit} bars (counted on each staff)
and 1 for {pdf_doubts_per_credit}. "Convert" starts it. It needs a paid plan or Credit Pack credits:
with neither, the button reads "Upgrade to convert"; with too few credits, "Top up". Opening a PDF and
seeing its total is free. While it runs, the card shows progress and the page can be closed. One PDF
converts at a time. "Stop" ends it and nothing is charged. When it's done, the score is in the song,
ready to sing, and the chat says what was fixed and which places to compare with the PDF. The form
below that message rates the conversion, and can give some credits back.
"Download score" saves it as MusicXML. If time or budget runs out first, the score isn't added to the
song: "Download the score so far" on the card saves the unfinished MusicXML, and credits are charged
only if part of it was converted.

## pdf_rating_and_rebate
When a PDF has been converted, a short form appears in the chat below the message that the score is
ready: "How do you rate the conversion?" Drag the slider from 0 ("Unusable") to 100 ("100% accurate"),
add a comment of up to 1,000 characters if you like, and send it with the button at the bottom.
Rating can give back part of the credits the conversion cost. This is a limited-time offer: it ends on
the same day for everyone, and each conversion has 30 days to claim. While the offer is open, the form
states the number of credits and the last day, and the button reads "Submit to claim" with that number.
Any rating, high or low, gives the same credits, once per conversion, and they are added to the account
at once. When the button reads just "Submit", there are no credits to claim, and the rating still helps
us improve.
To rate later, open the song again: the form is in its chat. If it was closed, "Rate to claim" or
"Rate this score" opens it again. A rating can be sent once. The form is for finished conversions: one
that was stopped, failed or ran out of time or budget has none.

## tracks_and_mixing
The "Tracks & Stems" panel lists every sung take and every instrument track. Each has Mute, Solo
and a volume slider, so one part can be made louder or softer than another. Instrument tracks also
have a sound selector to change the instrument, and the "Instrumental Level" slider sets all
instruments together. The song keeps the instruments you choose, and "Download zip" uses them in its
mixes and its MIDI file. Changing one is free, but the zip has to make its mixes again with the new
instrument, at the usual credits; the MIDI file costs nothing. Each sung take has a download button for its own audio.

## reverb
"Reverb", at the top of the "Tracks & Stems" panel, puts the whole mix in a room: "Studio",
"Concert hall", "Church" or "Cathedral". "Off" is the dry sound. Every new song starts in "Studio" at 30%,
the app's default, until its owner changes it. Songs added before Reverb came out start with it "Off". The knob beside the room sets how much of it is heard,
from 0 to 100%: turn the ring, drag up or down, or use the arrow keys. It works on everything that
plays together, not on one part. The song keeps its room and amount, and the Share page plays with
it. "Download mix (real-time)" and every mix in "Download zip" (the full mixes and the part-dominant
mixes) have the room; solo tracks and single-track downloads stay dry. Changing the room is free and
nothing is sung again, but the zip has to make its mixes again for a new room or amount, at the usual
credits. You can also ask in the chat, for example for church at 40%.

## download_mix
"Download mix (real-time)" in the score player saves what the player plays, with the current Mute,
Solo and volume settings, as one WAV file. It plays the song through in real time, so keep the tab
open until it finishes; it works for scores up to 5 minutes long. To get several sung parts and the
instruments in one file, sing each part as its own take (or use "Sing All"), then download the mix.

## score_view
"Page view" and "Horizontal view" change how the score is shown, and "Zoom in" / "Zoom out" change
its size. The chat panel can be collapsed to give the score more room. "Download score" saves the
score as a MusicXML file, and "Print score" prints it.

## sing_a_part
To sing one part, ask in the chat, for example "sing the soprano part". The buttons next to the
chat box set how the next take is sung. "Voice" picks the AI voice; "Auto" lets the model choose.
"Solfege" opens the solfège settings: "System" ("Movable Do" or "Fixed Do") and, for Movable Do,
"Mode" ("Major", "Minor - La based" or "Minor - Do based"); "Apply solfege settings" saves them.
"With Repeats" on sings the repeats; off sings the score in written order. Takes already sung keep
the settings they were sung with. To sing solfège instead of the lyrics, ask in the chat, for
example "sing the alto part in solfege / solfa". For every part at once, use "Sing All" and its
"Sing in" choice.

## sing_all
"Sing All" (the button above the chat box) sings every vocal part of the score in one go, and adds
the instrumentals. It opens a card in the chat with the parts, their AI voices and the credit total.
"Customise" opens the choices: tick or untick each part, pick each part's AI voice, "Sing in"
("Lyrics", "Solfège" or "Both"), "Verse", "Repeats", "Language", and "Style notes" for how
the voices should sound. The total updates after each change. "Sing it" starts it. It needs
a paid plan or Credit Pack credits: with neither, the button reads "Upgrade to sing"; with too few
credits it offers "Top up". While it runs, the card
shows each step and has a "Stop" button; what isn't sung is refunded. If a part can't be prepared,
the card says "Your song needs a decision": choose which parts to sing ("Sing as it is" keeps a part
that was split differently than expected), or "Cancel and refund". With no answer in 24 hours it is
cancelled and refunded. If some takes fail, "Retry failed parts" sings just those again.

## sing_all_download
When a Sing All finishes, "Download zip" appears at the bottom of its card, after the credits
charged, and next to the zoom buttons above the score. The zip is made from the song's latest takes,
including parts sung later in the chat: every sung take, a full mix for each of lyrics and solfège
that was sung, and, when the score has instruments, a part-dominant mix for each part, plus a README
with the song's info. The button shows the credits for the mixes it has to make; mixes already made
with the same takes, instruments and room are free. If the tab is in the background when Sing All finishes, the tab plays
a chime and its title is marked.

## share
The Share button above the score (or "Share" on a song in "My songs") makes a link anyone can open
to listen and follow the score. The first time, a notice explains what sharing means; choose
"Share" to accept. "Copy" copies the link. Listeners can play and pause, switch parts on and off,
switch between lyrics and solfège, zoom and change the view; they can't edit or download. Changes
made later show on the same link. "Turn off sharing" ends the link for good; sharing again makes a
new one. Share stays off until a part has been sung, and when sharing isn't available for the
account; its tooltip says why.

## song_info
The "Song info" button (ⓘ) by the song's title opens the song's details: "Title", "Subtitle",
"Composer", "Lyrics by", "Arranger", "Credits", "Score copyright", "Produced by" and "Description",
plus the "License" ("All rights reserved", "CC BY 4.0" or "Public domain (CC0)"). Fields come from
the score when it has them and can be edited; "Save" keeps them. The license covers the recording,
not the song itself. Voices are filled in from the sung parts. The info shows on the Share page and
in the Sing All zip's README.

## my_songs
"My songs" lists saved songs, most recent first. "Open" opens one; "Shared" marks a song with a
live link; "Share" and "Delete" are on each row. Uploading a score starts a new song.

## credits_and_plans
The "Upgrade" button at the top of the page opens the plans and the "Credit Pack", a one-off top-up
alongside any plan, the free one included. It also opens Sing All and PDF conversion on the free plan
while pack credits are left. An account can have up to 5 active packs. The credits next
to it show what's available; click them for the breakdown.
Subscribers manage or cancel their plan under "Billing" in the account menu. Each take's quote
shows its exact credits before it starts. Rating a converted PDF can give some credits back.

## credit_rates
| What | Credits | When it's charged |
|---|---|---|
| Converting a PDF to a score | {pdf_base_credits}, plus 1 for every {pdf_bars_per_credit} bars and 1 for {pdf_doubts_per_credit}, on the ticked pages. A bar counts once on each staff | once per conversion, when it ends. Stopped or failed: nothing |
| A sung take (lyrics or solfège) | 1 per {vocal_credit_seconds} seconds, rounded up | for each part, every time it's sung. Sing All with "Both" sings two takes per part |
| Instrumental accompaniment | 1 per {instrumental_credit_minutes} minutes, rounded up | once per uploaded score, however many instrument tracks it has |
| A mix file in Download zip | {mix_credits_per_file} per file | for each mix the zip has to make; a mix already made with the same takes, instruments and room is free |

Length follows the "With Repeats" setting, and the final charge uses the actual audio length.
Free: adding a MusicXML file, opening a PDF before converting it, splitting a part into singable lines,
"Download mix (real-time)", downloading takes, the zip's takes and README (only its new mixes cost
credits), sharing, and Song info. Credits for anything that isn't sung are refunded. Rating a converted
PDF can give some of its credits back, while that offer is open.
