const TRELIS_LANGUAGES = {
  hinglish: 'Hinglish',
  english: 'English',
  hindi: 'Hindi',
} as const;

const NEMOTRON_LANGUAGES = {
  ar: 'Arabic',
  bg: 'Bulgarian',
  cs: 'Czech',
  da: 'Danish',
  de: 'German',
  es: 'Spanish',
  et: 'Estonian',
  fi: 'Finnish',
  fr: 'French',
  hr: 'Croatian',
  hu: 'Hungarian',
  it: 'Italian',
  ja: 'Japanese',
  ko: 'Korean',
  nb: 'Norwegian Bokmål',
  nl: 'Dutch',
  pl: 'Polish',
  pt: 'Portuguese',
  ro: 'Romanian',
  ru: 'Russian',
  sk: 'Slovak',
  sv: 'Swedish',
  tr: 'Turkish',
  uk: 'Ukrainian',
  vi: 'Vietnamese',
  zh: 'Chinese',
} as const;

const INDICCONFORMER_LANGUAGES = {
  as: 'Assamese',
  bn: 'Bengali',
  brx: 'Bodo',
  doi: 'Dogri',
  gu: 'Gujarati',
  kn: 'Kannada',
  ks: 'Kashmiri',
  kok: 'Konkani',
  mai: 'Maithili',
  ml: 'Malayalam',
  mni: 'Manipuri',
  mr: 'Marathi',
  ne: 'Nepali',
  or: 'Odia',
  pa: 'Punjabi',
  sa: 'Sanskrit',
  sat: 'Santali',
  sd: 'Sindhi',
  ta: 'Tamil',
  te: 'Telugu',
  ur: 'Urdu',
} as const;

export const LOCAL_TRANSCRIPTION_LANGUAGES = {
  ...TRELIS_LANGUAGES,
  ...NEMOTRON_LANGUAGES,
  ...INDICCONFORMER_LANGUAGES,
};

export type LocalLanguageMode = keyof typeof LOCAL_TRANSCRIPTION_LANGUAGES;
export type TrelisProfileId = 'trelis-5' | 'trelis-10' | 'trelis-20';
export type TrelisRunProfileId = TrelisProfileId | 'trelis-auto';
export type ActiveLocalProfile = TrelisRunProfileId | 'nemotron-20' | 'indicconformer-20';

export function isLocalLanguageMode(value: unknown): value is LocalLanguageMode {
  return typeof value === 'string' && Object.prototype.hasOwnProperty.call(LOCAL_TRANSCRIPTION_LANGUAGES, value);
}

export function localLanguageMode(value: unknown): LocalLanguageMode {
  return isLocalLanguageMode(value) ? value : 'hinglish';
}

export function isTrelisProfile(profile: unknown): profile is TrelisProfileId {
  return profile === 'trelis-5' || profile === 'trelis-10' || profile === 'trelis-20';
}

export function trelisProfile(profile: unknown): TrelisProfileId {
  return isTrelisProfile(profile) ? profile : 'trelis-10';
}

export function localProfileForLanguage(language: LocalLanguageMode, chunkProfile: TrelisProfileId = 'trelis-10'): Exclude<ActiveLocalProfile, 'trelis-auto'> {
  if (language in TRELIS_LANGUAGES) return chunkProfile;
  if (language in NEMOTRON_LANGUAGES) return 'nemotron-20';
  return 'indicconformer-20';
}

export function localModelName(profile: string | undefined | null): string | undefined {
  switch (profile?.split('-')[0]) {
    case 'trelis': return 'Trelis';
    case 'nemotron': return 'Nemotron';
    case 'indicconformer': return 'IndicConformer';
    case 'apex': return 'Apex';
    default: return undefined;
  }
}

export function localActiveProfile(profile: string): profile is ActiveLocalProfile {
  return isTrelisProfile(profile) || profile === 'trelis-auto' || profile === 'nemotron-20' || profile === 'indicconformer-20';
}
