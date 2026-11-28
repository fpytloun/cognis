import { mount } from 'svelte';
import '../../../src/app.css';
import TimeRangeConsumers from './TimeRangeConsumers.svelte';

const query = new URLSearchParams(location.search);
const theme = query.get('theme') === 'light' ? 'light' : 'dark';
const root = document.documentElement;
root.dataset.theme = theme;
root.dataset.resolvedTheme = theme;
root.classList.toggle('dark', theme === 'dark');
mount(TimeRangeConsumers, { target: document.getElementById('app')!, props: { surface: query.get('surface') ?? 'usage' } });
