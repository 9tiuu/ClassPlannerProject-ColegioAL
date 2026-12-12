(() => {
    const $ = id => document.getElementById(id);

    const cards = [...document.querySelectorAll('#aulas-source [data-aula-id]')];
    const sections = [...document.querySelectorAll('#plano-colegio [data-section]')];
    const buttons = [...document.querySelectorAll('[data-open-section]')];

    const map = $('plano-colegio');
    const panel = $('section-list-panel');
    const list = $('section-list');

    const valid = value => ['1', '2', '3'].includes(String(value));

    // OBTENER AULAS SEGÚN SU SECTOR
    const cardsOf = sectionId => cards.filter(card => {
        return Number(card.getAttribute('data-sector')) === Number(sectionId);
    });

    let active = null;

    // ACTUALIZAR INTERFAZ
    const syncUI = () => {
        buttons.forEach(button => {
            const selected = button.dataset.openSection === active;

            button.setAttribute('aria-pressed', String(selected));
            button.classList.toggle('ring-4', selected);
            button.classList.toggle('ring-slate-300', selected);
            button.classList.toggle('dark:ring-slate-500', selected);
        });

        panel.classList.toggle('hidden', !active);
        panel.classList.toggle('flex', !!active);
        panel.classList.toggle('flex-col', !!active);

        map.classList.toggle(
            'hidden',
            !!active && window.matchMedia('(max-width: 767px)').matches
        );
    };

    // ABRIR SECTOR
    const openSection = sectionId => {
        sectionId = String(sectionId);

        if (!valid(sectionId)) return;

        active = sectionId;

        const selected = cardsOf(sectionId);

        $('selected-section-title').textContent = 'Sector ' + sectionId;
        $('selected-section-subtitle').textContent =
            'Aulas registradas en este sector';

        list.replaceChildren(
            ...selected.map(card => card.cloneNode(true))
        );

        $('section-list-empty').classList.toggle(
            'hidden',
            selected.length > 0
        );

        $('section-list-scroll').scrollTop = 0;

        syncUI();
    };

    // CERRAR SECTOR
    const closeSection = () => {
        active = null;
        syncUI();
    };

    // ACTUALIZAR CONTADORES
    sections.forEach(section => {
        const counter = section.querySelector('[data-count]');

        if (counter) {
            counter.textContent = cardsOf(section.dataset.section).length;
        }
    });

    // EVENTOS DE LOS SECTORES
    buttons.forEach(button => {
        button.addEventListener('click', () => {
            openSection(button.dataset.openSection);
        });
    });

    // CERRAR PANEL
    $('close-section-list').addEventListener('click', closeSection);

    // ADAPTAR INTERFAZ
    window.addEventListener('resize', syncUI);

    const searchInput = $('search-input');
    const table = $('data-table');

    if (searchInput && table) {
        const rows = [...table.querySelectorAll('tbody tr')];

        searchInput.addEventListener('input', () => {
            const search = searchInput.value
                .toLowerCase()
                .trim();

            rows.forEach(row => {
                const text = row.textContent.toLowerCase();

                row.classList.toggle(
                    'hidden',
                    !text.includes(search)
                );
            });
        });
    }
})();