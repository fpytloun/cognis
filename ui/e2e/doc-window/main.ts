import { mount } from 'svelte';
import Fixture from './Fixture.svelte';
import '../../src/app.css';
import { auth } from '../../src/lib/stores/auth';

await auth.bootstrap();
mount(Fixture, { target: document.getElementById('app')! });
