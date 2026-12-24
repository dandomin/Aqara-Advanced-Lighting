// Execute the PR's actual functions without loading Z2M or its device definitions.
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';
const source = readFileSync(new URL('./hardware/aqara_strip_t2_scene_test.mjs', import.meta.url), 'utf8');
const start = source.indexOf('const standaloneEffects');
const end = source.indexOf('export default');
if (start < 0 || end <= start) throw Error('Converter structure changed');
const execute = runInNewContext(source.slice(start, end) + '\nexecute', {
    Buffer, Zcl: {DataType: {}}, clusterName: 'aqaraStripT2',
});
const results = [];
for (const request of JSON.parse(readFileSync(0, 'utf8'))) {
    let payload;
    const entity = {
        read: async () => ({installedSegments: Buffer.alloc((request.count ?? 0) / 8, 255), musicEnabled: 0}),
        command: async (_, name, {scene}) => {
            payload = scene.toString('hex');
            return {status: 0};
        },
    };
    try {
        await execute(entity, request);
        results.push(payload);
    } catch (error) {
        results.push(error.message);
    }
}
console.log(JSON.stringify(results));
