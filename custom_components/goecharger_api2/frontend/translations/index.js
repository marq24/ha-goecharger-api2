import en from './en.js';
import de from './de.js';
// Single source of truth for supported card languages.
export const LANGUAGES = { en: { name: 'English', strings: en }, de: { name: 'Deutsch', strings: de } };
export function translate(language) {
  const key = String(language || 'en').toLowerCase().split('-')[0];
  return (LANGUAGES[key] || LANGUAGES.en).strings;
}
