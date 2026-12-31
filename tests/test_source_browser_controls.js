// Exercise the real source-selection and folder-name UI in headless Chromium.
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {mkdtempSync, rmSync} = require('node:fs');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const net = require('node:net');

const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

async function main() {
    const server = net.createServer();
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    const debugPort = server.address().port;
    await new Promise(resolve => server.close(resolve));
    const profile = mkdtempSync(join(tmpdir(), 'sdmp3-source-browser-'));
    const chrome = spawn(process.env.CHROMIUM || '/repl/tools/bin/chromium', [
        '--headless', '--no-sandbox', '--disable-dev-shm-usage',
        '--no-first-run', '--disable-background-networking',
        `--remote-debugging-port=${debugPort}`, `--user-data-dir=${profile}`,
        'about:blank',
    ], {stdio: 'ignore'});
    let socket;
    try {
        let pages;
        for (let i = 0; i < 100; i++) {
            try {
                pages = await (await fetch(`http://127.0.0.1:${debugPort}/json/list`)).json();
                if (pages.some(page => page.type === 'page')) break;
            } catch (_) {}
            await delay(100);
        }
        assert(pages, 'Chromium failed to start');
        socket = new WebSocket(pages.find(page => page.type === 'page').webSocketDebuggerUrl);
        await new Promise((resolve, reject) => {
            socket.addEventListener('open', resolve, {once: true});
            socket.addEventListener('error', reject, {once: true});
        });
        let sequence = 0;
        const pending = new Map();
        const exceptions = [];
        socket.addEventListener('message', event => {
            const message = JSON.parse(event.data);
            if (message.method === 'Runtime.exceptionThrown') {
                exceptions.push(message.params.exceptionDetails);
            }
            const request = pending.get(message.id);
            if (!request) return;
            pending.delete(message.id);
            if (message.error) request.reject(new Error(JSON.stringify(message.error)));
            else request.resolve(message.result);
        });
        const send = (method, params = {}) => new Promise((resolve, reject) => {
            const id = ++sequence;
            pending.set(id, {resolve, reject});
            socket.send(JSON.stringify({id, method, params}));
        });
        const evaluate = async expression => {
            const result = await send('Runtime.evaluate', {
                expression, returnByValue: true, awaitPromise: true,
            });
            if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
            return result.result.value;
        };
        const waitFor = async expression => {
            for (let i = 0; i < 100; i++) {
                if (await evaluate(expression)) return;
                await delay(100);
            }
            throw new Error('Timed out: ' + expression);
        };
        await send('Runtime.enable');
        await send('Page.navigate', {url: process.env.SDMP3_TEST_URL});
        await waitFor("document.readyState === 'complete' && typeof handleSourceCheckboxChange === 'function'");
        await send('Emulation.setDeviceMetricsOverride', {
            width:402, height:874, deviceScaleFactor:1, mobile:true
        });
        await send('Emulation.setTouchEmulationEnabled', {enabled:true, maxTouchPoints:1});
        const rangePoint = await evaluate(`(() => {
            const rect = document.getElementById('rangeSelectBtn').getBoundingClientRect();
            return {x:rect.x + rect.width / 2, y:rect.y + rect.height / 2};
        })()`);
        const tapRange = async () => {
            await send('Input.dispatchTouchEvent', {type:'touchStart', touchPoints:[rangePoint]});
            await send('Input.dispatchTouchEvent', {type:'touchEnd', touchPoints:[]});
            await delay(100);
        };
        const inactiveRangeBackground = await evaluate(
            "getComputedStyle(document.getElementById('rangeSelectBtn')).backgroundColor");
        await tapRange();
        assert.equal(await evaluate('rangeSelectionEnabled'), true);
        await tapRange();
        const rangeOff = await evaluate(`({
            enabled:rangeSelectionEnabled,
            pressed:document.getElementById('rangeSelectBtn').getAttribute('aria-pressed'),
            active:document.getElementById('rangeSelectBtn').classList.contains('is-active'),
            label:document.getElementById('rangeSelectBtn').textContent.trim(),
            background:getComputedStyle(document.getElementById('rangeSelectBtn')).backgroundColor
        })`);
        assert.equal(rangeOff.enabled, false, JSON.stringify(rangeOff));
        assert.equal(rangeOff.pressed, 'false', JSON.stringify(rangeOff));
        assert.equal(rangeOff.active, false, JSON.stringify(rangeOff));
        assert.equal(rangeOff.label, '', JSON.stringify(rangeOff));
        assert.equal(rangeOff.background, inactiveRangeBackground, JSON.stringify(rangeOff));

        const data = JSON.parse(process.env.SDMP3_SOURCE_CASE);
        const parentMarkup = await evaluate(
            `itemRowHtml(${JSON.stringify({
                path: data.searchPath, name: 'مرئيات', is_dir: true,
            })}, {searchMode:true})`
        );
        assert(parentMarkup.includes('>رياضيات</span>'), parentMarkup);
        assert(!parentMarkup.includes('الأب:'), parentMarkup);
        assert(parentMarkup.includes('class="item-parent"'), parentMarkup);

        await evaluate(`(() => {
            selectedPaths.clear(); excludedPaths.clear(); queueTree = [];
            const tree = document.getElementById('treeContainer');
            appendItemRows(tree, [{path:${JSON.stringify(data.container)}, name:'حاوية', is_dir:true}]);
            const cb = tree.querySelector('.checkbox');
            cb.checked = true;
            toggleSelect(cb, true);
        })()`);
        let full = await evaluate(`({
            selected: isPathSelected(${JSON.stringify(data.container)}),
            mode: document.querySelector('#treeContainer .checkbox').dataset.selectionMode
        })`);
        assert.equal(full.selected, true);
        assert.equal(full.mode, 'full');

        await evaluate(`(async () => {
            const cb = document.querySelector('#treeContainer .checkbox');
            cb.checked = false;
            await toggleSelect(cb, true);
        })()`);
        await waitFor(`excludedPaths.has(${JSON.stringify(data.childFolder)})`);
        const containerOnly = await evaluate(`({
            folder: isPathSelected(${JSON.stringify(data.container)}),
            child: isPathSelected(${JSON.stringify(data.childFolder)}),
            excludes: Array.from(excludedPaths),
            mixed: document.querySelector('#treeContainer .checkbox').indeterminate
        })`);
        assert.equal(containerOnly.folder, true, JSON.stringify(containerOnly));
        assert.equal(containerOnly.child, false, JSON.stringify(containerOnly));
        assert(containerOnly.excludes.includes(data.childFolder), JSON.stringify(containerOnly));
        assert(containerOnly.excludes.includes(data.childFile), JSON.stringify(containerOnly));
        assert.equal(containerOnly.mixed, true, JSON.stringify(containerOnly));

        const deepBranch = await evaluate(`(async () => {
            await includeSourcePath(${JSON.stringify(data.deepFolder)}, true);
            return {
                selected: isPathSelected(${JSON.stringify(data.deepFolder)}),
                containerPathKept: isPathSelected(${JSON.stringify(data.childFolder)}),
                siblingExcluded: !isPathSelected(${JSON.stringify(data.videoFolder)}),
                originalRootKept: selectedPaths.has(${JSON.stringify(data.container)}),
                separateRootAdded: selectedPaths.has(${JSON.stringify(data.deepFolder)})
            };
        })()`);
        assert.equal(deepBranch.selected, true, JSON.stringify(deepBranch));
        assert.equal(deepBranch.containerPathKept, true, JSON.stringify(deepBranch));
        assert.equal(deepBranch.siblingExcluded, true, JSON.stringify(deepBranch));
        assert.equal(deepBranch.originalRootKept, true, JSON.stringify(deepBranch));
        assert.equal(deepBranch.separateRootAdded, false, JSON.stringify(deepBranch));

        await evaluate(`(async () => {
            selectedPaths.clear(); excludedPaths.clear(); queueTree = [];
            selectedPaths.set(${JSON.stringify(data.container)}, true);
            excludedPaths.add(${JSON.stringify(data.childFolder)});
            refreshCheckboxStates();
            const tree = document.getElementById('treeContainer');
            appendItemRows(tree, [{path:${JSON.stringify(data.childFolder)}, name:'مختار', is_dir:true}]);
            const cb = tree.querySelector('.checkbox');
            cb.checked = true;
            await toggleSelect(cb, true);
        })()`);
        const restoredChild = await evaluate(`({
            selected: isPathSelected(${JSON.stringify(data.childFolder)}),
            stillExcluded: excludedPaths.has(${JSON.stringify(data.childFolder)})
        })`);
        assert.equal(restoredChild.selected, true, JSON.stringify(restoredChild));
        assert.equal(restoredChild.stillExcluded, false, JSON.stringify(restoredChild));
        assert.equal(await evaluate(`selectedPaths.has(${JSON.stringify(data.deepFolder)})`), false);

        await evaluate(`(async () => {
            const tree = document.getElementById('treeContainer');
            appendItemRows(tree, [{path:${JSON.stringify(data.container)}, name:'حاوية', is_dir:true}]);
            let cb = tree.querySelector('.checkbox');
            cb.checked = false;
            await toggleSelect(cb, true);
            cb = tree.querySelector('.checkbox');
            cb.checked = false;
            await toggleSelect(cb, true);
            cb = tree.querySelector('.checkbox');
            cb.checked = true;
            await toggleSelect(cb, true);
        })()`);
        const cycledFolder = await evaluate(`({
            selected: isPathSelected(${JSON.stringify(data.container)}),
            excludes: Array.from(excludedPaths)
        })`);
        assert.equal(cycledFolder.selected, true, JSON.stringify(cycledFolder));
        assert.equal(cycledFolder.excludes.length, 0, JSON.stringify(cycledFolder));

        await evaluate(`(async () => {
            selectedPaths.clear(); excludedPaths.clear(); queueTree = [];
            rangeSelectionEnabled = false; rangeAnchorPath = '';
            const tree = document.getElementById('treeContainer');
            appendItemRows(tree, ${JSON.stringify(data.rangeItems)});
            toggleRangeSelectionMode();
            const boxes = visibleSourceCheckboxes();
            await rangeSelectionTap(boxes[0], false, false, false);
            await rangeSelectionTap(boxes[2], false, false, false);
        })()`);
        const ranged = await evaluate(`({
            paths: Array.from(selectedPaths.keys()),
            active: document.getElementById('rangeSelectBtn').getAttribute('aria-pressed')
        })`);
        assert.deepEqual(ranged.paths, data.rangeItems.map(item => item.path), JSON.stringify(ranged));
        assert.equal(ranged.active, 'true');

        const reversedRange = await evaluate(`(async () => {
            selectedPaths.clear(); excludedPaths.clear(); queueTree = [];
            toggleRangeSelectionMode();
            toggleRangeSelectionMode();
            const tree = document.getElementById('treeContainer');
            appendItemRows(tree, ${JSON.stringify(data.rangeItems)});
            const boxes = visibleSourceCheckboxes();
            await rangeSelectionTap(boxes[2], false, false, false);
            await rangeSelectionTap(boxes[0], false, false, false);
            return Array.from(selectedPaths.keys());
        })()`);
        assert.deepEqual(reversedRange, data.rangeItems.map(item => item.path), JSON.stringify(reversedRange));

        const modalRange = await evaluate(`(() => {
            selectedPaths.clear(); excludedPaths.clear(); bulkSelectedPaths.clear(); queueTree = [];
            rangeSelectionEnabled = false; rangeAnchorPath = '';
            bulkRangeEnabled = false; bulkRangeAnchorKey = '';
            setGroupStatus('');
            const modalItems = ${JSON.stringify(data.rangeItems)};
            modalItems.forEach(item => selectedPaths.set(item.path, !!item.is_dir));
            document.getElementById('selectedModal').style.display = 'flex';
            renderSelectedRows();
            const list = document.getElementById('selectedList');
            const boxes = Array.from(list.querySelectorAll('.bulk-item-check'));
            const button = document.getElementById('bulkRangeBtn');
            const label = button.textContent;
            toggleBulkRangeMode();
            boxes[0].checked = true;
            boxes[0].dispatchEvent(new Event('change', {bubbles:true}));
            const afterStart = {
                selected: bulkSelectedPaths.size,
                anchor: bulkRangeAnchorKey,
                text: button.textContent.trim(),
                status: document.getElementById('groupStatusHint').textContent
            };
            boxes[2].checked = true;
            boxes[2].dispatchEvent(new Event('change', {bubbles:true}));
            return {
                paths: Array.from(bulkSelectedPaths),
                visible: boxes.map(box => bulkItemKey(box)),
                afterStart,
                text: button.textContent.trim(),
                stableLabel: label === button.textContent,
                active: button.getAttribute('aria-pressed'),
                endMarked: boxes[2].closest('.selected-row').classList.contains('bulk-range-anchor'),
                noSourceHint: !document.getElementById('rangeSelectHint')
            };
        })()`);
        assert.equal(modalRange.afterStart.selected, 0, JSON.stringify(modalRange));
        assert.equal(modalRange.afterStart.anchor, modalRange.visible[0], JSON.stringify(modalRange));
        assert.equal(modalRange.afterStart.text, '', JSON.stringify(modalRange));
        assert.equal(modalRange.afterStart.status, '', JSON.stringify(modalRange));
        assert.deepEqual(modalRange.paths, modalRange.visible, JSON.stringify(modalRange));
        assert.equal(modalRange.text, '', JSON.stringify(modalRange));
        assert.equal(modalRange.stableLabel, true, JSON.stringify(modalRange));
        assert.equal(modalRange.active, 'true', JSON.stringify(modalRange));
        assert.equal(modalRange.endMarked, true, JSON.stringify(modalRange));
        assert.equal(modalRange.noSourceHint, true, JSON.stringify(modalRange));

        const exclusionsClosed = await evaluate(`(() => {
            selectedPaths.clear(); excludedPaths.clear(); queueTree = [];
            selectedPaths.set(${JSON.stringify(data.container)}, true);
            excludedPaths.add(${JSON.stringify(data.childFile)});
            excludedPaths.add(${JSON.stringify(data.childFolder)});
            selectedExclusionsOpen = false;
            renderSelectedRows();
            const details = document.getElementById('selectedExclusions');
            return {open:details.open, rows:details.querySelectorAll('.excluded-compact-row').length,
                count:details.querySelector('summary').textContent,
                icon:!!document.querySelector('#bulkRangeBtn svg')};
        })()`);
        assert.equal(exclusionsClosed.open, false);
        assert.equal(exclusionsClosed.rows, 0);
        assert(exclusionsClosed.count.includes('(2)'), JSON.stringify(exclusionsClosed));
        assert.equal(exclusionsClosed.icon, true);
        await evaluate("document.querySelector('#selectedExclusions summary').click()");
        await waitFor("document.querySelectorAll('.excluded-compact-row').length === 2");
        const compactRows = await evaluate(`(() => {
            const row = document.querySelector('.excluded-compact-row');
            return {height:row.getBoundingClientRect().height,
                restoreHeight:row.querySelector('button').getBoundingClientRect().height};
        })()`);
        assert(compactRows.height <= 40, JSON.stringify(compactRows));
        assert(compactRows.restoreHeight <= 30, JSON.stringify(compactRows));
        await evaluate("document.querySelector('.excluded-restore').click()");
        await waitFor(`!excludedPaths.has(${JSON.stringify(data.childFile)})`);
        assert.equal(await evaluate("document.getElementById('selectedExclusions').open"), true);
        await evaluate("document.querySelector('#selectedExclusions summary').click()");
        await delay(50);
        await evaluate("renderSelectedRows()");
        assert.equal(await evaluate("document.getElementById('selectedExclusions').open"), false);

        const autocomplete = await evaluate(`(async () => {
            selectedPaths.clear(); excludedPaths.clear(); queueTree = [];
            document.getElementById('selectedModal').style.display = 'flex';
            document.getElementById('custom_dest_path').value = ${JSON.stringify(data.destination)};
            groupSuggestionCache.delete(${JSON.stringify(data.destination)});
            groupSuggestionRequests.delete(${JSON.stringify(data.destination)});
            startNewGroup();
            const input = document.getElementById('gtRenameInput');
            input.value = '';
            groupRename.value = '';
            refreshGroupNameSuggestions(input);
            await new Promise(resolve => setTimeout(resolve, 250));
            return Array.from(document.querySelectorAll('#gtRenameSuggestions .queue-name-suggestion'))
                .map(node => node.textContent);
        })()`);
        assert(autocomplete.includes('Music'), JSON.stringify(autocomplete));
        assert(autocomplete.includes('Movies'), JSON.stringify(autocomplete));
        assert(!autocomplete.includes('Deep'), JSON.stringify(autocomplete));
        assert.equal(autocomplete.length, 16, JSON.stringify(autocomplete));

        const cachedAutocomplete = await evaluate(`(() => {
            const original = window.fetch;
            let calls = 0;
            window.fetch = function() { calls++; return original.apply(this, arguments); };
            const input = document.getElementById('gtRenameInput');
            input.value = 'Z'; groupRename.value = 'Z';
            for (let i = 0; i < 10; i++) refreshGroupNameSuggestions(input);
            window.fetch = original;
            return {calls, count:document.querySelectorAll('#gtRenameSuggestions button').length};
        })()`);
        assert.equal(cachedAutocomplete.calls, 0, JSON.stringify(cachedAutocomplete));
        assert.equal(cachedAutocomplete.count, 16, JSON.stringify(cachedAutocomplete));

        await evaluate(`(() => {
            const input = document.getElementById('gtRenameInput');
            input.value = 'Music'; groupRename.value = 'Music';
            commitGroupRename();
        })()`);
        await waitFor("!!document.querySelector('#selectedList .queue-created-dot.is-existing')");
        const existingFolder = await evaluate(`(() => {
            const row = document.querySelector('#selectedList .queue-node.is-created');
            return {existing:!!row.querySelector('.is-existing'),
                empty:row.querySelector('.queue-empty-tag').hidden};
        })()`);
        assert.equal(existingFolder.existing, true, JSON.stringify(existingFolder));
        assert.equal(existingFolder.empty, true, JSON.stringify(existingFolder));

        await evaluate(`(() => {
            queueTree = [makeCreatedNode('Music similar')];
            renderGroupUI();
        })()`);
        await delay(300);
        assert.equal(await evaluate(
            "!!document.querySelector('#selectedList .queue-created-dot.is-existing')"
        ), false);

        // Existence follows the complete destination path, including nesting.
        await evaluate(`(() => {
            queueTree = [makeCreatedNode('Music')];
            queueTree[0].children.push(makeCreatedNode('Deep'));
            renderGroupUI();
        })()`);
        await waitFor("document.querySelectorAll('#selectedList .queue-created-dot.is-existing').length === 2");
        await evaluate(`(() => {
            const inner = queueTree[0].children[0];
            moveQueueNode(inner, null);
            renderGroupUI();
        })()`);
        await waitFor("document.querySelectorAll('#selectedList .queue-created-dot.is-existing').length === 1");
        await evaluate(`updateDestPath(${JSON.stringify(data.container)})`);
        await waitFor("document.querySelectorAll('#selectedList .queue-created-dot.is-existing').length === 0");

        const nameFormat = await evaluate(`(() => {
            const select = document.getElementById('jocTemplate');
            select.value = '5';
            return {value:select.value, label:JOC_TEMPLATE_LABELS[select.value],
                    saved:gatherIndexSettings().joc_template};
        })()`);
        assert.equal(nameFormat.value, '5');
        assert.equal(nameFormat.label, 'الاسم فقط');
        assert.equal(nameFormat.saved, '5');

        const rootDrop = await evaluate(`(() => {
            cancelGroupRename();
            queueTree = [makeCreatedNode('Outer')];
            const inner = makeCreatedNode('Inner');
            queueTree[0].children.push(inner);
            renderGroupUI();
            const list = document.getElementById('selectedList');
            const rect = list.getBoundingClientRect();
            const target = dropTargetFor({closest: () => null}, {
                x: rect.left + 2, y: rect.top + 2
            });
            const applied = applyQueueDrop(target, {value: String(inner.id)});
            const toggle = queueNodeRow(queueTree[0], 0, null)
                .querySelector('.selected-browse-toggle');
            return {
                rootTarget: !!(target && target.root),
                applied,
                innerAtRoot: queueTree.some(node => node.id === inner.id),
                openChevron: toggle.classList.contains('open')
            };
        })()`);
        assert.equal(rootDrop.rootTarget, true, JSON.stringify(rootDrop));
        assert.equal(rootDrop.applied, true, JSON.stringify(rootDrop));
        assert.equal(rootDrop.innerAtRoot, true, JSON.stringify(rootDrop));
        assert.equal(rootDrop.openChevron, true, JSON.stringify(rootDrop));
        await evaluate(`(() => {
            selectedPaths.clear(); excludedPaths.clear(); queueTree = [];
            selectedPaths.set(${JSON.stringify(data.container)}, true);
            selectedBrowseCache.set(${JSON.stringify(data.container)}, [
                {path:${JSON.stringify(data.childFolder)}, name:'Audio', is_dir:true},
                {path:${JSON.stringify(data.childFile)}, name:'track.mp3', is_dir:false}
            ]);
            selectedBrowseExpanded.add(${JSON.stringify(data.container)});
            rangeSelectionEnabled = true; rangeAnchorPath = 'unchanged-source-anchor';
            bulkRangeEnabled = true;
            renderSelectedRows();
            document.querySelector('.selected-browse-row input[value=' +
                CSS.escape(${JSON.stringify(data.childFile)}) + ']').click();
        })()`);
        await waitFor(`excludedPaths.has(${JSON.stringify(data.childFile)})`);
        const childUnchecked = await evaluate(`(() => {
            const box = Array.from(document.querySelectorAll('.selected-browse-checkbox'))
                .find(box => box.value === ${JSON.stringify(data.childFile)});
            const row = box.closest('.selected-browse-row');
            return {checked:box.checked, excluded:!isPathSelected(box.value),
                parent:selectedPaths.has(${JSON.stringify(data.container)}),
                sourceAnchor:rangeAnchorPath, background:getComputedStyle(row).backgroundColor,
                border:getComputedStyle(row).borderTopWidth};
        })()`);
        assert.equal(childUnchecked.checked, false, JSON.stringify(childUnchecked));
        assert.equal(childUnchecked.excluded, true, JSON.stringify(childUnchecked));
        assert.equal(childUnchecked.parent, true, JSON.stringify(childUnchecked));
        assert.equal(childUnchecked.sourceAnchor, 'unchanged-source-anchor', JSON.stringify(childUnchecked));
        assert.equal(childUnchecked.background, 'rgba(0, 0, 0, 0)', JSON.stringify(childUnchecked));
        assert.equal(childUnchecked.border, '0px', JSON.stringify(childUnchecked));
        await evaluate(`(() => {
            const box = Array.from(document.querySelectorAll('.selected-browse-checkbox'))
                .find(box => box.value === ${JSON.stringify(data.childFile)});
            box.closest('.selected-browse-row').querySelector('label').click();
        })()`);
        await waitFor(`isPathSelected(${JSON.stringify(data.childFile)})`);
        const legacyChild = await evaluate(`(() => {
            selectedPaths.set(${JSON.stringify(data.childFile)}, false);
            renderSelectedRows();
            const box = Array.from(document.querySelectorAll('.selected-browse-checkbox'))
                .find(box => box.value === ${JSON.stringify(data.childFile)});
            box.click();
            return {explicit:selectedPaths.has(box.value), selected:isPathSelected(box.value)};
        })()`);
        assert.equal(legacyChild.explicit, false, JSON.stringify(legacyChild));
        assert.equal(legacyChild.selected, false, JSON.stringify(legacyChild));
        await evaluate(`(() => {
            const box = Array.from(document.querySelectorAll('.selected-browse-checkbox'))
                .find(box => box.value === ${JSON.stringify(data.childFolder)});
            box.click();
        })()`);
        await waitFor(`excludedPaths.has(${JSON.stringify(data.childFolder)})`);
        assert.equal(await evaluate(`isPathSelected(${JSON.stringify(data.deepFolder)})`), false);
        const pathFolderChild = await evaluate(`(() => {
            selectedPaths.clear(); excludedPaths.clear(); queueTree = [];
            selectedPaths.set(${JSON.stringify(data.container)}, true);
            selectedBrowseCache.set(${JSON.stringify(data.container)}, [
                {path:${JSON.stringify(data.childFolder)}, name:'Audio', is_dir:true},
                {path:${JSON.stringify(data.childFile)}, name:'track.mp3', is_dir:false}
            ]);
            const parent = makePathNode(${JSON.stringify(data.container)}, true);
            queueTree = [parent];
            const child = makeCreatedNode('داخل المصدر');
            parent.children.push(child);
            moveQueueNode(child, parent);
            renderSelectedRows();
            const row = document.querySelector('#selectedList .queue-node.is-created');
            const parentRow = document.querySelector('#selectedList .queue-node[data-path=' +
                CSS.escape(${JSON.stringify(data.container)}) + ']');
            return {
                childVisible: !!row && row.textContent.includes('داخل المصدر'),
                parentOpen: parentRow && parentRow.querySelector('.selected-browse-toggle')
                    .classList.contains('open'),
                parentExpanded: selectedBrowseExpanded.has(${JSON.stringify(data.container)}),
                count: parentRow ? (parentRow.querySelector('.queue-node-count') || {}).textContent : null
            };
        })()`);
        assert.equal(pathFolderChild.childVisible, true, JSON.stringify(pathFolderChild));
        assert.equal(pathFolderChild.parentOpen, true, JSON.stringify(pathFolderChild));
        assert.equal(pathFolderChild.parentExpanded, true, JSON.stringify(pathFolderChild));
        assert.equal(pathFolderChild.count, '1', JSON.stringify(pathFolderChild));

        const backgroundUi = await evaluate(`(async () => {
            openSettings();
            showSettingsTab('index');
            applyIndexSettingsToUI({...savedIndexSettings, joc_mp3_index:true,
                mp3_to_dest:false, joc_review_txt:false, joc_download_txt:false,
                mask_mode:'file', background_audio:false, background_volume:0.02});
            const hiddenInitially = getComputedStyle(
                document.getElementById('backgroundAudioOptions')).display === 'none';
            document.getElementById('jocBackgroundAudio').click();
            const shown = getComputedStyle(
                document.getElementById('backgroundAudioOptions')).display === 'flex';
            window._backgroundFetch = window.fetch;
            window._audioRequest = null;
            window.fetch = async function(url, options) {
                if (url === '/api/tts/background') {
                    return new Response(JSON.stringify({success:true, name:'خلفية.mp3'}));
                }
                if (url === '/api/joc_index') {
                    return new Response(JSON.stringify({success:true, output:'اسم الملف.'}));
                }
                if (url === '/api/tts_index') {
                    window._audioRequest = JSON.parse(options.body);
                    return new Response(JSON.stringify({success:true}));
                }
                return window._backgroundFetch.apply(this, arguments);
            };
            await uploadBackgroundAudio(new File(['test'], 'خلفية.mp3', {type:'audio/mpeg'}));
            document.getElementById('backgroundVolume').value = '0.07';
            customUploaded = 'مقدمة.mp3';
            document.getElementById('custom_dest_path').value = ${JSON.stringify(data.destination)};
            document.getElementById('jocFileName').value = 'AudioTest';
            const result = {hiddenInitially, shown,
                uploaded:backgroundUploaded, volume:gatherIndexSettings().background_volume,
                intro:maskMode, inputEnabled:!document.getElementById('jocBackgroundFile').disabled};
            submitJocIndex();
            return result;
        })()`);
        assert.equal(backgroundUi.hiddenInitially, true, JSON.stringify(backgroundUi));
        assert.equal(backgroundUi.shown, true, JSON.stringify(backgroundUi));
        assert.equal(backgroundUi.uploaded, 'خلفية.mp3', JSON.stringify(backgroundUi));
        assert.equal(backgroundUi.volume, '0.07', JSON.stringify(backgroundUi));
        assert.equal(backgroundUi.intro, 'file', JSON.stringify(backgroundUi));
        assert.equal(backgroundUi.inputEnabled, true, JSON.stringify(backgroundUi));
        await waitFor('window._audioRequest !== null');
        const audioRequest = await evaluate('window._audioRequest');
        assert.equal(audioRequest.obfuscate, 'file', JSON.stringify(audioRequest));
        assert.equal(audioRequest.background_audio, true, JSON.stringify(audioRequest));
        assert.equal(audioRequest.background_volume, 0.07, JSON.stringify(audioRequest));
        await evaluate('window.fetch = window._backgroundFetch');
        const resumedPoll = await evaluate(`(async () => {
            clearTimeout(statusTimeout);
            const original = window.fetch;
            let calls = 0, staleSignal, resolveStale;
            window.fetch = function(url, options) {
                if (String(url).startsWith('/transfer/status')) {
                    calls++;
                    if (calls === 1) {
                        staleSignal = options.signal;
                        return new Promise(resolve => { resolveStale = resolve; });
                    }
                    return Promise.resolve(new Response(JSON.stringify({status:'idle'})));
                }
                return original.apply(this, arguments);
            };
            try {
                const first = checkTransferStatus();
                document.dispatchEvent(new Event('visibilitychange'));
                await new Promise(resolve => setTimeout(resolve, 50));
                resolveStale(new Response(JSON.stringify({status:'done', action:'copy', copied:9999})));
                await first;
                return {calls, aborted:staleSignal.aborted,
                    staleApplied:!!(terminalTransferData && terminalTransferData.copied === 9999)};
            } finally {
                window.fetch = original;
                clearTimeout(statusTimeout);
            }
        })()`);
        assert.equal(resumedPoll.calls, 2, JSON.stringify(resumedPoll));
        assert.equal(resumedPoll.aborted, true, JSON.stringify(resumedPoll));
        assert.equal(resumedPoll.staleApplied, false, JSON.stringify(resumedPoll));
        assert.deepEqual(exceptions, [], JSON.stringify(exceptions));
        console.log('Source browser: parent labels, tri-state folders, touch ranges, one-level autocomplete and root drop passed.');
    } finally {
        if (socket) socket.close();
        chrome.kill('SIGTERM');
        await Promise.race([
            new Promise(resolve => chrome.once('exit', resolve)), delay(3000),
        ]);
        if (chrome.exitCode === null) chrome.kill('SIGKILL');
        rmSync(profile, {recursive: true, force: true, maxRetries: 5, retryDelay: 100});
    }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
