// Sentinel ML pipeline: data (DVC) → validate → train → evaluate → quality gate
// (MLflow champion) → detector image with the approved model → Docker Hub →
// Ansible deploy → verify the cluster serves the new model version.
pipeline {
    agent any

    parameters {
        booleanParam(name: 'FORCE', defaultValue: false,
                     description: 'Retrain even if no ML code, params or data changed')
    }

    options {
        timestamps()
        disableConcurrentBuilds()
        buildDiscarder(logRotator(numToKeepStr: '20'))
        timeout(time: 30, unit: 'MINUTES')
    }

    triggers {
        githubPush()
        pollSCM('H/5 * * * *')
    }

    environment {
        PATH                = "/Applications/Docker.app/Contents/Resources/bin:/opt/homebrew/bin:/usr/local/bin:${env.PATH}"
        DOCKER_HOST         = "unix://${env.HOME}/.docker/run/docker.sock"
        REGISTRY            = 'saivenkat1507'
        KUBE_CONTEXT        = 'sentinel'
        MLFLOW_TRACKING_URI = 'http://localhost:5050'
        DVC                 = '.venv/bin/dvc'
        PY                  = '.venv/bin/python'
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
                script {
                    env.GIT_SHA = sh(script: 'git rev-parse --short=12 HEAD', returnStdout: true).trim()
                    // Retrain only when something the model depends on changed.
                    def changed = sh(script: "git diff --name-only HEAD~1 HEAD -- ml sentinel/detector || true",
                                     returnStdout: true).trim()
                    env.RETRAIN = (params.FORCE || changed) ? 'true' : 'false'
                    currentBuild.description = "commit ${env.GIT_SHA}" + (env.RETRAIN == 'true' ? '' : ' (no ML changes)')
                }
            }
        }

        stage('Setup and unit tests') {
            when { environment name: 'RETRAIN', value: 'true' }
            steps {
                sh '''
                    scripts/test.sh detector             # creates .venv, installs ML deps, runs detector tests
                '''
            }
            post { always { junit testResults: 'reports/junit-detector.xml', allowEmptyResults: true } }
        }

        stage('Pull dataset (DVC)') {
            when { environment name: 'RETRAIN', value: 'true' }
            steps {
                sh '''
                    $DVC remote add --local --force -d store "$HOME/.sentinel/dvc-remote"
                    $DVC pull
                '''
            }
        }

        stage('Validate, train, evaluate (dvc repro)') {
            when { environment name: 'RETRAIN', value: 'true' }
            steps {
                // featurize validates the raw data and fails the build on a broken dataset.
                sh '$DVC repro ml/dvc.yaml && $DVC metrics show'
            }
        }

        stage('Quality gate + register (MLflow)') {
            when { environment name: 'RETRAIN', value: 'true' }
            steps {
                // Exit code 1 when the candidate doesn't beat the champion: the build stops here.
                sh '$PY -m ml.src.promote'
                script {
                    env.MODEL_VERSION = sh(script: "$PY -c \"import json;print(json.load(open('ml/models/metadata.json'))['model_version'])\"",
                                           returnStdout: true).trim()
                    env.DETECTOR_TAG = "model-v${env.MODEL_VERSION}-${env.GIT_SHA}"
                }
            }
        }

        stage('Build detector image') {
            when { environment name: 'RETRAIN', value: 'true' }
            steps {
                sh '''
                    docker build -f sentinel/detector/Dockerfile \
                      --build-arg GIT_SHA=$GIT_SHA --build-arg MODEL_VERSION=$MODEL_VERSION \
                      -t $REGISTRY/sentinel-detector:$DETECTOR_TAG .
                '''
            }
        }

        stage('Push to Docker Hub') {
            when { environment name: 'RETRAIN', value: 'true' }
            steps {
                withCredentials([usernamePassword(credentialsId: 'vault-approle',
                                                  usernameVariable: 'VAULT_ROLE_ID',
                                                  passwordVariable: 'VAULT_SECRET_ID')]) {
                    sh '''
                        export DOCKER_CONFIG="$WORKSPACE/.docker"
                        mkdir -p "$DOCKER_CONFIG" && echo '{}' > "$DOCKER_CONFIG/config.json"
                        scripts/ci_vault_docker_login.sh
                        docker push $REGISTRY/sentinel-detector:$DETECTOR_TAG
                        docker logout
                    '''
                }
            }
        }

        stage('Deploy detector') {
            when { environment name: 'RETRAIN', value: 'true' }
            steps {
                dir('ansible') {
                    sh 'ANSIBLE_VENV_PYTHON=$WORKSPACE/.venv/bin/python ansible-playbook detector.yml'
                }
            }
        }

        stage('Verify') {
            when { environment name: 'RETRAIN', value: 'true' }
            steps {
                sh '''
                    served=$(kubectl --context $KUBE_CONTEXT -n sentinel exec deploy/sentinel-detector -- \
                      python -c "import json,urllib.request as u;print(json.load(u.urlopen('http://127.0.0.1:8000/status'))['model']['model_version'])")
                    echo "cluster serves model v$served (registered v$MODEL_VERSION)"
                    test "$served" = "$MODEL_VERSION"
                '''
            }
        }
    }

    post {
        success { echo "ML pipeline finished for ${env.GIT_SHA}" + (env.MODEL_VERSION ? " → model v${env.MODEL_VERSION}" : '') }
        failure { echo 'ML pipeline failed; the previously deployed detector keeps running.' }
        always  { sh 'rm -rf "$WORKSPACE/.docker" || true' }
    }
}
